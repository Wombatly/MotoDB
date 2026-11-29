import ipaddress
import json
import re
import shutil
import tempfile
import zipfile
from app.timeutils import utcnow
from functools import wraps
from pathlib import Path
from time import monotonic

from flask import Blueprint, abort, render_template, request, redirect, url_for, flash, current_app, send_file
from flask_login import login_user, logout_user, login_required, current_user
from werkzeug.utils import secure_filename

from app import db
from app.export_pdf import build_motorcycle_pdf
from app.models import User, Motorcycle, MotorcycleDocument, MotorcycleImage, ServiceEntry, TechnicalSpec, ServiceChecklist

auth_bp = Blueprint('auth', __name__)

AUTH_ATTEMPTS = {}
AUTH_RATE_LIMIT_WINDOW_SECONDS = 15 * 60
LOGIN_MAX_FAILURES = 5
REGISTER_MAX_POSTS = 10
EXPORT_SPOOL_BYTES = 4 * 1024 * 1024

# Bewusst einfach: genau ein "@", kein Whitespace, Domain mit Punkt.
EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
MAX_EMAIL_LENGTH = 120  # entspricht User.email
MAX_USERNAME_LENGTH = 80  # entspricht User.username


def normalize_email(value):
    """E-Mail fuer Speicherung/Vergleich vereinheitlichen; None bei ungueltigem Format."""
    email = (value or "").strip().lower()
    if not email or len(email) > MAX_EMAIL_LENGTH or not EMAIL_PATTERN.match(email):
        return None
    return email


def password_problem(password, password_confirm):
    """Meldung, wenn ein neues Passwort die Regeln verletzt; sonst None."""
    if len(password) < 8:
        return 'Das Passwort muss mindestens 8 Zeichen lang sein.'
    if password != password_confirm:
        return 'Die Passwörter stimmen nicht überein.'
    return None


def admin_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if not current_user.is_authenticated or not current_user.is_admin:
            flash('Du hast keine Berechtigung für diese Seite.', 'danger')
            return redirect(url_for('main.index'))
        return f(*args, **kwargs)
    return decorated_function


def client_rate_limit_id():
    return request.remote_addr or "unknown"


def is_loopback_address(value):
    try:
        return ipaddress.ip_address(value).is_loopback
    except ValueError:
        return False


def ip_rate_limit_usable():
    """Ob remote_addr einen einzelnen Client identifiziert.

    Hinter einem Reverse Proxy ohne MOTODB_TRUST_PROXY_HEADERS sehen alle
    Requests wie 127.0.0.1 aus. Ein IP-basiertes Limit wuerde dann alle
    Nutzer gemeinsam aussperren, sobald irgendjemand das Limit erreicht.
    """
    if current_app.config.get("MOTODB_TRUST_PROXY_HEADERS"):
        return True
    return not is_loopback_address(request.remote_addr or "")


def auth_rate_limit_key(scope, identifier=""):
    return f"{scope}:{client_rate_limit_id()}:{identifier.strip().lower()}"


def login_rate_limit_keys(email):
    keys = [auth_rate_limit_key("login-email", email)]
    if ip_rate_limit_usable():
        keys.insert(0, auth_rate_limit_key("login-ip"))
    return keys


def register_rate_limit_keys():
    return [auth_rate_limit_key("register")] if ip_rate_limit_usable() else []


def prune_auth_attempts(now=None, window_seconds=AUTH_RATE_LIMIT_WINDOW_SECONDS):
    """Abgelaufene Eintraege entfernen.

    Jeder Login-Versuch legt einen Key pro E-Mail an; ohne Aufraeumen wuechse
    das Dict mit jeder probierten Adresse unbegrenzt (Speicher-DoS ueber die
    Login-Seite). Laeuft bei jedem Auth-Request, das Dict ist klein.
    """
    now = monotonic() if now is None else now
    for key in [key for key, attempts in AUTH_ATTEMPTS.items()
                if not attempts or now - attempts[-1] >= window_seconds]:
        AUTH_ATTEMPTS.pop(key, None)


def recent_auth_attempts(key, window_seconds=AUTH_RATE_LIMIT_WINDOW_SECONDS):
    now = monotonic()
    prune_auth_attempts(now, window_seconds)
    attempts = [
        timestamp
        for timestamp in AUTH_ATTEMPTS.get(key, [])
        if now - timestamp < window_seconds
    ]
    if attempts:
        AUTH_ATTEMPTS[key] = attempts
    else:
        AUTH_ATTEMPTS.pop(key, None)
    return attempts


def is_auth_rate_limited(keys, limit):
    return any(len(recent_auth_attempts(key)) >= limit for key in keys)


def record_auth_attempt(keys):
    now = monotonic()
    for key in keys:
        attempts = recent_auth_attempts(key)
        attempts.append(now)
        AUTH_ATTEMPTS[key] = attempts


def clear_auth_attempts(keys):
    for key in keys:
        AUTH_ATTEMPTS.pop(key, None)


def user_motorcycle_ids(user_id):
    return [row[0] for row in Motorcycle.query.with_entities(Motorcycle.id).filter_by(user_id=user_id)]


def delete_user_uploads(user):
    upload_folder = Path(current_app.config['UPLOAD_FOLDER'])
    for motorcycle_id in user_motorcycle_ids(user.id):
        motorcycle_upload_folder = upload_folder / str(motorcycle_id)
        if motorcycle_upload_folder.exists():
            shutil.rmtree(motorcycle_upload_folder)


def _iso(value):
    return value.isoformat() if value else None


def export_folder_name(motorcycle, used_names):
    base_name = secure_filename(f"{motorcycle.marke}_{motorcycle.modell}").strip("_") or f"motorrad_{motorcycle.id}"
    folder_name = base_name
    suffix = 2
    while folder_name in used_names:
        folder_name = f"{base_name}_{suffix}"
        suffix += 1
    used_names.add(folder_name)
    return folder_name


def write_export_file(zf, upload_root, relative_path, target_prefix):
    if not relative_path:
        return None
    file_path = upload_root / relative_path
    if not file_path.exists() or not file_path.is_file():
        return None
    archive_name = Path(target_prefix) / file_path.name
    zf.write(file_path, archive_name.as_posix())
    return archive_name.as_posix()


@auth_bp.route('/register', methods=['GET', 'POST'])
def register():
    if not current_app.config["MOTODB_ALLOW_REGISTRATION"]:
        abort(404)

    if request.method == 'POST':
        rate_limit_keys = register_rate_limit_keys()
        if is_auth_rate_limited(rate_limit_keys, REGISTER_MAX_POSTS):
            flash('Zu viele Registrierungsversuche. Bitte warte kurz und versuche es erneut.', 'danger')
            return redirect(url_for('auth.register'))
        record_auth_attempt(rate_limit_keys)

        username = request.form.get('username', '').strip()
        raw_email = request.form.get('email', '').strip()
        password = request.form.get('password', '')
        password_confirm = request.form.get('password_confirm', '')
        consent = request.form.get('consent') == 'on'

        if not all([username, raw_email, password, password_confirm]):
            flash('Alle Felder sind erforderlich.', 'danger')
            return redirect(url_for('auth.register'))

        if len(username) > MAX_USERNAME_LENGTH:
            flash(f'Der Benutzername darf höchstens {MAX_USERNAME_LENGTH} Zeichen lang sein.', 'danger')
            return redirect(url_for('auth.register'))

        email = normalize_email(raw_email)
        if not email:
            flash('Bitte gib eine gültige E-Mail-Adresse ein.', 'danger')
            return redirect(url_for('auth.register'))

        if not consent:
            flash('Bitte bestätige die Datenschutzhinweise.', 'danger')
            return redirect(url_for('auth.register'))

        problem = password_problem(password, password_confirm)
        if problem:
            flash(problem, 'danger')
            return redirect(url_for('auth.register'))

        if User.query.filter_by(username=username).first():
            flash('Benutzername existiert bereits.', 'danger')
            return redirect(url_for('auth.register'))

        if User.query.filter(db.func.lower(User.email) == email).first():
            flash('Email existiert bereits.', 'danger')
            return redirect(url_for('auth.register'))

        user = User(username=username, email=email, consent_accepted_at=utcnow())
        user.set_password(password)
        db.session.add(user)
        db.session.commit()

        flash(f'Willkommen, {username}! Bitte melde dich an.', 'success')
        return redirect(url_for('auth.login'))

    return render_template('auth/register.html')


@auth_bp.route('/login', methods=['GET', 'POST'])
def login():
    if current_app.config["MOTODB_PUBLIC_HOSTING"] and not request.is_secure:
        return render_template('auth/login.html', https_required=True), 400

    if request.method == 'POST':
        email = request.form.get('email', '').strip().lower()
        password = request.form.get('password', '')
        rate_limit_keys = login_rate_limit_keys(email)

        if is_auth_rate_limited(rate_limit_keys, LOGIN_MAX_FAILURES):
            flash('Zu viele Anmeldeversuche. Bitte warte kurz und versuche es erneut.', 'danger')
            return redirect(url_for('auth.login'))

        if not email or not password:
            record_auth_attempt(rate_limit_keys)
            flash('Email und Passwort erforderlich.', 'danger')
            return redirect(url_for('auth.login'))

        user = User.query.filter(db.func.lower(User.email) == email).first()

        if not user or not user.check_password(password):
            record_auth_attempt(rate_limit_keys)
            flash('Email oder Passwort falsch.', 'danger')
            return redirect(url_for('auth.login'))

        clear_auth_attempts(rate_limit_keys)
        login_user(user)
        user.last_login = utcnow()
        db.session.commit()

        return redirect(url_for('main.index'))

    return render_template('auth/login.html', https_required=False)


@auth_bp.route('/logout', methods=['POST'])
@login_required
def logout():
    logout_user()
    flash('Du wurdest abgemeldet.', 'info')
    return redirect(url_for('auth.login'))


@auth_bp.route('/account/password', methods=['GET', 'POST'])
@login_required
def change_password():
    if request.method == 'POST':
        current_password = request.form.get('current_password', '')
        password = request.form.get('password', '')
        password_confirm = request.form.get('password_confirm', '')

        if not all([current_password, password, password_confirm]):
            flash('Alle Felder sind erforderlich.', 'danger')
            return redirect(url_for('auth.change_password'))

        if not current_user.check_password(current_password):
            flash('Das aktuelle Passwort ist falsch.', 'danger')
            return redirect(url_for('auth.change_password'))

        problem = password_problem(password, password_confirm)
        if problem:
            flash(problem, 'danger')
            return redirect(url_for('auth.change_password'))

        current_user.set_password(password)
        db.session.commit()
        # Der neue Hash beendet alle Sitzungen (siehe User.get_id); diese
        # Sitzung mit dem neuen Fingerprint fortsetzen.
        login_user(current_user._get_current_object())
        flash('Dein Passwort wurde geändert. Andere Geräte wurden abgemeldet.', 'success')
        return redirect(url_for('main.index'))

    return render_template('auth/change_password.html')


@auth_bp.route('/user/export')
@login_required
def user_export():
    motorcycles = Motorcycle.query.filter_by(user_id=current_user.id).order_by(Motorcycle.marke, Motorcycle.modell).all()
    upload_root = Path(current_app.config['UPLOAD_FOLDER'])
    used_names = set()
    folder_names = {
        motorcycle.id: export_folder_name(motorcycle, used_names)
        for motorcycle in motorcycles
    }
    # Das ZIP kann bis zum Speicherlimit des Accounts plus PDFs gross werden;
    # ab wenigen MB wird es deshalb auf die Platte ausgelagert statt komplett im
    # RAM gehalten (parallele Exporte wuerden sonst den Server aushungern).
    zip_buffer = tempfile.SpooledTemporaryFile(max_size=EXPORT_SPOOL_BYTES)
    with zipfile.ZipFile(zip_buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(
            'profil.json',
            json.dumps(
                {
                    'user': {
                        'id': current_user.id,
                        'email': current_user.email,
                        'username': current_user.username,
                        'created_at': current_user.created_at.isoformat(),
                    },
                    'motorcycles': [
                        {
                            'id': motorcycle.id,
                            'ordner': folder_names[motorcycle.id],
                            'marke': motorcycle.marke,
                            'modell': motorcycle.modell,
                        }
                        for motorcycle in motorcycles
                    ],
                },
                indent=2,
                ensure_ascii=False,
            ),
        )

        for motorcycle in motorcycles:
            folder_name = folder_names[motorcycle.id]
            folder_path = Path(folder_name)

            gallery_images = list(
                MotorcycleImage.query.filter_by(motorcycle_id=motorcycle.id)
                .order_by(MotorcycleImage.position, MotorcycleImage.id)
                .all()
            )
            if not gallery_images and motorcycle.bild:
                gallery_images = [MotorcycleImage(path=motorcycle.bild, position=0)]

            image_entries = []
            for index, image in enumerate(gallery_images, start=1):
                archive_path = write_export_file(
                    zf,
                    upload_root,
                    image.path,
                    folder_path / 'bilder',
                )
                image_entries.append(
                    {
                        'index': index,
                        'path': image.path,
                        'original_name': image.original_name,
                        'ist_titelbild': image.path == motorcycle.bild,
                        'datei': archive_path,
                    }
                )

            service_entries = []
            services = (
                ServiceEntry.query.filter_by(user_id=current_user.id, motorrad_id=motorcycle.id)
                .order_by(ServiceEntry.datum.desc(), ServiceEntry.id.desc())
                .all()
            )
            for service in services:
                receipt_archive = write_export_file(
                    zf,
                    upload_root,
                    service.beleg,
                    folder_path / 'belege',
                )
                service_entries.append(
                    {
                        'id': service.id,
                        'titel': service.titel,
                        'datum': _iso(service.datum),
                        'kilometerstand': service.kilometerstand,
                        'beschreibung': service.beschreibung,
                        'kosten': service.kosten,
                        'kategorie': service.kategorie,
                        'naechster_service_km': service.naechster_service_km,
                        'naechster_service_datum': _iso(service.naechster_service_datum),
                        'beleg_originalname': service.beleg_originalname,
                        'beleg_datei': receipt_archive,
                        'created_at': service.created_at.isoformat(),
                        'updated_at': service.updated_at.isoformat(),
                    }
                )

            documents = (
                MotorcycleDocument.query.filter_by(user_id=current_user.id, motorrad_id=motorcycle.id)
                .order_by(MotorcycleDocument.created_at, MotorcycleDocument.id)
                .all()
            )
            document_entries = []
            for document in documents:
                document_archive = write_export_file(
                    zf,
                    upload_root,
                    document.path,
                    folder_path / 'dokumente',
                )
                document_entries.append(
                    {
                        'id': document.id,
                        'titel': document.titel,
                        'kategorie': document.kategorie,
                        'original_name': document.original_name,
                        'datei': document_archive,
                        'created_at': document.created_at.isoformat(),
                        'updated_at': document.updated_at.isoformat(),
                    }
                )

            specs = (
                TechnicalSpec.query.filter_by(user_id=current_user.id, motorrad_id=motorcycle.id)
                .order_by(TechnicalSpec.kategorie, TechnicalSpec.name)
                .all()
            )
            spec_entries = [
                {
                    'id': spec.id,
                    'name': spec.name,
                    'wert': spec.wert,
                    'einheit': spec.einheit,
                    'kategorie': spec.kategorie,
                    'quelle': spec.quelle,
                    'created_at': spec.created_at.isoformat(),
                    'updated_at': spec.updated_at.isoformat(),
                }
                for spec in specs
            ]

            checklists = (
                ServiceChecklist.query.filter_by(user_id=current_user.id, motorrad_id=motorcycle.id)
                .order_by(ServiceChecklist.created_at, ServiceChecklist.id)
                .all()
            )
            checklist_entries = []
            for checklist in checklists:
                checklist_entries.append(
                    {
                        'id': checklist.id,
                        'titel': checklist.titel,
                        'intervall_km': checklist.intervall_km,
                        'intervall_monate': checklist.intervall_monate,
                        'datum': _iso(checklist.datum),
                        'kilometerstand': checklist.kilometerstand,
                        'anmerkungen': checklist.anmerkungen,
                        'is_template': checklist.is_template,
                        'source_template_id': checklist.source_template_id,
                        'completed_at': _iso(checklist.completed_at),
                        'created_at': checklist.created_at.isoformat(),
                        'updated_at': checklist.updated_at.isoformat(),
                        'items': [
                            {
                                'id': item.id,
                                'position': item.position,
                                'text': item.text,
                                'kommentar_vorlage': item.kommentar_vorlage,
                                'erledigt': item.erledigt,
                                'anmerkung': item.anmerkung,
                                'updated_at': item.updated_at.isoformat(),
                            }
                            for item in checklist.items
                        ],
                    }
                )

            motorcycle_data = {
                'motorrad': {
                    'id': motorcycle.id,
                    'marke': motorcycle.marke,
                    'modell': motorcycle.modell,
                    'baujahr': motorcycle.baujahr,
                    'kilometerstand': motorcycle.kilometerstand,
                    'kaufpreis': motorcycle.kaufpreis,
                    'hubraum': motorcycle.hubraum,
                    'ps': motorcycle.ps,
                    'farbe': motorcycle.farbe,
                    'kaufdatum': _iso(motorcycle.kaufdatum),
                    'kennzeichen': motorcycle.kennzeichen,
                    'vin': motorcycle.vin,
                    'erstzulassung': _iso(motorcycle.erstzulassung),
                    'verkauft_am': _iso(motorcycle.verkauft_am),
                    'verkaufspreis': motorcycle.verkaufspreis,
                    'notizen': motorcycle.notizen,
                    'titelbild': motorcycle.bild,
                    'created_at': motorcycle.created_at.isoformat(),
                    'updated_at': motorcycle.updated_at.isoformat(),
                },
                'bilder': image_entries,
                'dokumente': document_entries,
                'services': service_entries,
                'technische_daten': spec_entries,
                'checklisten': checklist_entries,
            }

            zf.writestr(
                (folder_path / 'daten.json').as_posix(),
                json.dumps(motorcycle_data, indent=2, ensure_ascii=False),
            )

            title_rel = motorcycle.bild or (gallery_images[0].path if gallery_images else None)
            title_image_path = None
            if title_rel:
                candidate = upload_root / title_rel
                if candidate.exists() and candidate.is_file():
                    title_image_path = str(candidate)
            pdf_bytes = build_motorcycle_pdf(
                motorcycle, services, specs, checklists, documents, title_image_path
            )
            zf.writestr((folder_path / 'zusammenfassung.pdf').as_posix(), pdf_bytes)

    zip_buffer.seek(0)
    return send_file(
        zip_buffer,
        mimetype='application/zip',
        as_attachment=True,
        download_name='meineGarage.zip'
    )


@auth_bp.route('/user/delete', methods=['GET', 'POST'])
@login_required
def user_delete():
    if request.method == 'POST':
        confirmation = request.form.get('confirmation', '').lower()
        if confirmation != 'jaloeschen':
            flash('Bestätigung falsch. Konto wurde nicht gelöscht.', 'danger')
            return redirect(url_for('auth.user_delete'))

        # Ohne Admin legt der naechste Start den Default-Admin mit bekanntem
        # Passwort an; den letzten Admin deshalb nicht loeschen lassen.
        if current_user.is_admin and User.query.filter_by(is_admin=True).count() <= 1:
            flash('Du bist der letzte Admin. Ernenne zuerst einen anderen Admin.', 'danger')
            return redirect(url_for('auth.user_delete'))

        delete_user_uploads(current_user)
        db.session.delete(current_user)
        db.session.commit()

        logout_user()
        flash('Dein Konto und alle Daten wurden gelöscht.', 'info')
        return redirect(url_for('auth.login'))

    return render_template('auth/delete_account.html')


@auth_bp.route('/admin/users')
@login_required
@admin_required
def admin_users():
    from app.routes import get_disk_usage, user_storage_usage_bytes, MAX_USER_STORAGE_BYTES

    users = User.query.order_by(User.username, User.email).all()
    user_storage = {user.id: user_storage_usage_bytes(user.id) for user in users}
    stats = {
        "users": len(users),
        "motorcycles": Motorcycle.query.count(),
        "services": ServiceEntry.query.count(),
        "checklists": ServiceChecklist.query.count(),
        "admins": sum(1 for user in users if user.is_admin),
    }
    return render_template(
        'admin/users.html',
        users=users,
        stats=stats,
        disk_usage=get_disk_usage(),
        user_storage=user_storage,
        storage_limit=MAX_USER_STORAGE_BYTES,
    )


@auth_bp.route('/admin/users/<int:user_id>/toggle-admin', methods=['POST'])
@login_required
@admin_required
def toggle_admin(user_id):
    if user_id == current_user.id:
        flash('Du kannst deine eigenen Admin-Rechte nicht ändern.', 'danger')
        return redirect(url_for('auth.admin_users'))

    user = db.get_or_404(User, user_id)
    user.is_admin = not user.is_admin
    db.session.commit()

    status = 'Admin' if user.is_admin else 'Nutzer'
    flash(f'{user.email} ist jetzt {status}.', 'success')
    return redirect(url_for('auth.admin_users'))


@auth_bp.route('/admin/users/<int:user_id>/delete', methods=['POST'])
@login_required
@admin_required
def admin_delete_user(user_id):
    if user_id == current_user.id:
        flash('Du kannst dein eigenes Admin-Konto nicht löschen.', 'danger')
        return redirect(url_for('auth.admin_users'))

    user = db.get_or_404(User, user_id)
    if user.is_admin and User.query.filter_by(is_admin=True).count() <= 1:
        flash('Der letzte Admin kann nicht gelöscht werden.', 'danger')
        return redirect(url_for('auth.admin_users'))

    email = user.email
    delete_user_uploads(user)
    db.session.delete(user)
    db.session.commit()

    flash(f'{email} wurde mit allen zugehörigen Daten gelöscht.', 'success')
    return redirect(url_for('auth.admin_users'))
