import json
import os
import tempfile
import unittest
import zipfile
from datetime import date
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from PIL import Image
from werkzeug.datastructures import FileStorage

from app import create_app, db
from app.models import Motorcycle, MotorcycleImage, ServiceChecklist, ServiceChecklistItem, ServiceEntry, TechnicalSpec, User
from app.utils import (
    MAX_CHECKLIST_ITEMS,
    MAX_CSV_FILE_BYTES,
    MAX_CSV_ROWS,
    MAX_IMAGE_PIXELS,
    parse_checklist_csv,
    parse_checklist_item_file,
    parse_technical_csv,
)


class SecurityTestCase(unittest.TestCase):
    def build_app(self, tempdir, **env_overrides):
        env = {
            "DATABASE_URL": f"sqlite:///{os.path.join(tempdir, 'motodb.sqlite3')}",
            "MOTORRAD_INSTANCE_PATH": os.path.join(tempdir, "instance"),
            "MOTORRAD_UPLOAD_FOLDER": os.path.join(tempdir, "uploads"),
            "SECRET_KEY": "test-secret-key-for-security-tests",
        }
        env.update(env_overrides)
        with patch.dict(os.environ, env, clear=True):
            app = create_app()
        app.config.update(TESTING=True)
        from app.auth import AUTH_ATTEMPTS
        AUTH_ATTEMPTS.clear()
        return app

    def session_id(self, app, user_id):
        """Wert fuer session["_user_id"] im Format von User.get_id()."""
        with app.app_context():
            return db.session.get(User, user_id).get_id()

    def add_user(self, app, username, password="passwort-123", **fields):
        with app.app_context():
            user = User(username=username, email=f"{username}@example.com", **fields)
            user.set_password(password)
            db.session.add(user)
            db.session.commit()
            return user.id

    def login(self, app, username, password="passwort-123"):
        client = app.test_client()
        response = client.post("/login", data={"email": f"{username}@example.com", "password": password})
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response.headers["Location"].endswith("/"))
        return client

    def test_upload_path_with_dot_segments_cannot_reach_foreign_files(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            owner_id = self.add_user(app, "owner")
            other_id = self.add_user(app, "other")
            with app.app_context():
                own = Motorcycle(user_id=owner_id, marke="Honda", modell="CB500")
                foreign = Motorcycle(user_id=other_id, marke="BMW", modell="R80")
                db.session.add_all([own, foreign])
                db.session.commit()
                own_id, foreign_id = own.id, foreign.id
            secret = Path(tempdir, "uploads", str(foreign_id), "documents", "schein.pdf")
            secret.parent.mkdir(parents=True)
            secret.write_bytes(b"%PDF-1.4 GEHEIM")
            mine = Path(tempdir, "uploads", str(own_id), "documents", "eigen.pdf")
            mine.parent.mkdir(parents=True)
            mine.write_bytes(b"%PDF-1.4 EIGEN")

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, owner_id)
                session["_fresh"] = True

            for url in (
                f"/uploads/{own_id}/../{foreign_id}/documents/schein.pdf",
                f"/uploads/{own_id}/%2e%2e/{foreign_id}/documents/schein.pdf",
                f"/uploads/{own_id}/documents/../../{foreign_id}/documents/schein.pdf",
            ):
                response = client.get(url)
                self.assertEqual(response.status_code, 403, url)
                self.assertNotIn(b"GEHEIM", response.data)
            self.assertEqual(client.get(f"/uploads/{own_id}/../../motodb.sqlite3").status_code, 400)
            self.assertEqual(client.get(f"/uploads/{own_id}/documents/fehlt.pdf").status_code, 404)
            self.assertEqual(client.get("/uploads/²/documents/eigen.pdf").status_code, 404)
            self.assertEqual(client.get(f"/uploads/{own_id}/documents").status_code, 404)
            own_response = client.get(f"/uploads/{own_id}/documents/eigen.pdf")
            self.assertEqual(own_response.status_code, 200)
            self.assertIn(b"EIGEN", own_response.data)
            own_response.close()

    def test_sessions_end_on_password_change_and_do_not_survive_account_reuse(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            app.config.update(WTF_CSRF_ENABLED=False)

            # Passwortwechsel: dieses Geraet bleibt angemeldet, das andere nicht.
            self.add_user(app, "pw")
            first, second = self.login(app, "pw"), self.login(app, "pw")
            first.post("/account/password", data={
                "current_password": "passwort-123",
                "password": "neues-passwort-1",
                "password_confirm": "neues-passwort-1",
            })
            self.assertEqual(first.get("/").status_code, 200)
            self.assertEqual(second.get("/").status_code, 302)

            # Geloeschtes Konto: ein noch angemeldetes Geraet darf das neue
            # Konto mit derselben (wiederverwendeten) ID nicht sehen.
            deleted_id = self.add_user(app, "weg")
            device_a, device_b = self.login(app, "weg"), self.login(app, "weg")
            device_a.post("/user/delete", data={"confirmation": "jaloeschen"})
            new_id = self.add_user(app, "neu")
            self.assertEqual(new_id, deleted_id)
            self.assertEqual(device_b.get("/").status_code, 302)

            # Sitzungen im alten Format (nur ID) und kaputte Werte gelten als
            # abgemeldet statt einen 500er auszuloesen.
            for value in (str(new_id), f"{new_id}:ä", "²:abc", f"{new_id}:", "x" * 40):
                legacy = app.test_client()
                with legacy.session_transaction() as session:
                    session["_user_id"] = value
                    session["_fresh"] = True
                self.assertEqual(legacy.get("/").status_code, 302, value)

    def test_last_admin_cannot_delete_own_account(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            app.config.update(WTF_CSRF_ENABLED=False)
            admin = app.test_client()
            admin.post("/login", data={"email": "admin@localhost", "password": "change-me-please"})

            response = admin.post("/user/delete", data={"confirmation": "jaloeschen"}, follow_redirects=True)
            self.assertIn("letzte Admin", response.get_data(as_text=True))
            with app.app_context():
                self.assertEqual(User.query.filter_by(is_admin=True).count(), 1)

            # Mit zweitem Admin ist das Loeschen erlaubt.
            self.add_user(app, "zweiter", is_admin=True)
            admin.post("/user/delete", data={"confirmation": "jaloeschen"})
            with app.app_context():
                self.assertEqual([u.username for u in User.query.filter_by(is_admin=True)], ["zweiter"])

    def test_registered_admin_username_is_not_promoted_when_no_admin_exists(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            # Kein Admin mehr, aber jemand hat sich als "admin" registriert.
            with app.app_context():
                User.query.filter_by(is_admin=True).delete()
                db.session.commit()
            self.add_user(app, "admin", password="eigenes-passwort")

            with self.assertLogs("app", level="WARNING") as logs:
                restarted = self.build_app(tempdir)
            self.assertTrue(any("blockiert den Default-Admin" in line for line in logs.output))
            with restarted.app_context():
                self.assertEqual(User.query.filter_by(is_admin=True).count(), 0)

    def make_png_upload(self):
        image_buffer = BytesIO()
        image = Image.new("RGB", (16, 16), color=(20, 80, 140))
        image.save(image_buffer, format="PNG")
        image_buffer.seek(0)
        return image_buffer

    def test_public_hosting_requires_non_default_secret(self):
        with tempfile.TemporaryDirectory() as tempdir:
            env = {
                "DATABASE_URL": f"sqlite:///{os.path.join(tempdir, 'motodb.sqlite3')}",
                "MOTORRAD_INSTANCE_PATH": os.path.join(tempdir, "instance"),
                "MOTODB_PUBLIC_HOSTING": "true",
            }
            with patch.dict(os.environ, env, clear=True):
                with self.assertRaisesRegex(RuntimeError, "SECRET_KEY"):
                    create_app()

    def test_public_hosting_disables_registration_and_adds_browser_guards(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(
                tempdir,
                MOTODB_PUBLIC_HOSTING="true",
                MOTODB_ADMIN_USERNAME="admin",
                MOTODB_ADMIN_EMAIL="admin@example.com",
                MOTODB_ADMIN_PASSWORD="public-test-password",
            )

            client = app.test_client()
            login_response = client.get("/login", base_url="https://motodb.example")

            self.assertEqual(login_response.status_code, 200)
            self.assertEqual(client.get("/register").status_code, 404)
            self.assertIn("frame-ancestors 'none'", login_response.headers["Content-Security-Policy"])
            self.assertIn("max-age=31536000", login_response.headers["Strict-Transport-Security"])
            self.assertIn(
                "Secure",
                "; ".join(login_response.headers.getlist("Set-Cookie")),
            )

    def test_public_hosting_explains_http_login_block(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(
                tempdir,
                MOTODB_PUBLIC_HOSTING="true",
                MOTODB_ADMIN_USERNAME="admin",
                MOTODB_ADMIN_EMAIL="admin@example.com",
                MOTODB_ADMIN_PASSWORD="public-test-password",
            )
            client = app.test_client()

            login_response = client.get("/login", base_url="http://motodb.example")
            csrf_response = client.post(
                "/login",
                base_url="http://motodb.example",
                data={"email": "admin@example.com", "password": "public-test-password"},
            )

            self.assertEqual(login_response.status_code, 400)
            self.assertIn(b"HTTPS", login_response.data)
            self.assertIn(b"MOTODB_PUBLIC_HOSTING", login_response.data)
            self.assertEqual(csrf_response.status_code, 400)
            self.assertIn(b"HTTPS", csrf_response.data)

    def test_csrf_rejects_post_without_token_and_logout_is_not_get(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            client = app.test_client()

            self.assertEqual(
                client.post("/login", data={"email": "nobody@example.com", "password": "wrong"}).status_code,
                400,
            )
            self.assertEqual(client.get("/logout").status_code, 405)

    def test_login_rate_limit_blocks_repeated_failures(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            app.config.update(WTF_CSRF_ENABLED=False)
            with app.app_context():
                user = User(username="limited", email="limited@example.com")
                user.set_password("correct-password")
                db.session.add(user)
                db.session.commit()

            client = app.test_client()
            for _ in range(5):
                response = client.post(
                    "/login",
                    data={"email": "limited@example.com", "password": "wrong-password"},
                )
                self.assertEqual(response.status_code, 302)

            blocked_response = client.post(
                "/login",
                data={"email": "limited@example.com", "password": "correct-password"},
                follow_redirects=True,
            )

            self.assertEqual(blocked_response.status_code, 200)
            self.assertIn("Zu viele Anmeldeversuche".encode("utf-8"), blocked_response.data)

    def test_uploads_require_login_and_motorcycle_ownership(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            with app.app_context():
                owner = User(username="owner", email="owner@example.com")
                owner.set_password("owner-password")
                other_user = User(username="other", email="other@example.com")
                other_user.set_password("other-password")
                db.session.add_all([owner, other_user])
                db.session.flush()
                motorcycle = Motorcycle(user_id=owner.id, marke="Honda", modell="CB500")
                db.session.add(motorcycle)
                db.session.commit()
                other_user_id = other_user.id
                motorcycle_id = motorcycle.id

            client = app.test_client()
            upload_url = f"/uploads/{motorcycle_id}/images/bild.jpg"
            self.assertEqual(client.get(upload_url).status_code, 302)

            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, other_user_id)
                session["_fresh"] = True

            self.assertEqual(client.get(upload_url).status_code, 403)

    def test_upload_validation_rejects_fake_images_and_normalizes_valid_images(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            app.config.update(WTF_CSRF_ENABLED=False)
            with app.app_context():
                user = User(username="uploader", email="uploader@example.com")
                user.set_password("uploader-password")
                db.session.add(user)
                db.session.flush()
                motorcycle = Motorcycle(user_id=user.id, marke="Honda", modell="CB500")
                db.session.add(motorcycle)
                db.session.commit()
                user_id = user.id
                motorcycle_id = motorcycle.id

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, user_id)
                session["_fresh"] = True

            invalid_response = client.post(
                f"/motorrad/{motorcycle_id}/bearbeiten",
                data={
                    "marke": "Honda",
                    "modell": "CB500",
                    "bilder": (BytesIO(b"not actually an image"), "fake.jpg"),
                },
                content_type="multipart/form-data",
            )

            self.assertEqual(invalid_response.status_code, 302)
            with app.app_context():
                self.assertEqual(MotorcycleImage.query.count(), 0)

            valid_response = client.post(
                f"/motorrad/{motorcycle_id}/bearbeiten",
                data={
                    "marke": "Honda",
                    "modell": "CB500",
                    "bilder": (self.make_png_upload(), "bike.png"),
                },
                content_type="multipart/form-data",
            )

            self.assertEqual(valid_response.status_code, 302)
            with app.app_context():
                image = MotorcycleImage.query.one()
                self.assertTrue(image.path.endswith(".jpg"))
                stored_path = Path(app.config["UPLOAD_FOLDER"]) / image.path
                self.assertTrue(stored_path.exists())
                self.assertEqual(stored_path.read_bytes()[:2], b"\xff\xd8")

    def test_checklist_item_pdf_import_rejects_invalid_and_oversized_files(self):
        invalid_pdf = FileStorage(stream=BytesIO(b"not a pdf"), filename="liste.pdf")
        oversized_text = FileStorage(
            stream=BytesIO(b"x" * (2 * 1024 * 1024 + 2)),
            filename="liste.txt",
        )

        self.assertEqual(parse_checklist_item_file(invalid_pdf), [])
        self.assertEqual(parse_checklist_item_file(oversized_text), [])

    def test_user_settings_offer_profile_deletion(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            with app.app_context():
                user = User(username="rider", email="rider@example.com")
                user.set_password("rider-password")
                db.session.add(user)
                db.session.commit()
                user_id = user.id

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, user_id)
                session["_fresh"] = True

            response = client.get("/einstellungen")

            self.assertEqual(response.status_code, 200)
            self.assertIn(b"Einstellungen", response.data)
            self.assertIn(b"Profil l", response.data)
            self.assertIn(b"/user/export", response.data)
            self.assertIn(b"Vorlagen", response.data)
            self.assertIn(b"Checklisten", response.data)
            self.assertIn(b"Datenblatt", response.data)
            self.assertIn(b"Import", response.data)
            self.assertIn(b"CSV-Vorlage", response.data)
            self.assertNotIn("Datenblatt öffnen".encode("utf-8"), response.data)
            self.assertNotIn(b"Checkliste anlegen", response.data)
            self.assertNotIn(b"Sicherungsort", response.data)
            self.assertNotIn(b"Speicherplatz", response.data)

    def test_admin_uses_garage_with_extra_user_management(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            with app.app_context():
                admin = User.query.filter_by(is_admin=True).one()
                user = User(username="rider", email="rider@example.com")
                user.set_password("rider-password")
                db.session.add(user)
                db.session.flush()
                admin_motorcycle = Motorcycle(user_id=admin.id, marke="BMW", modell="R80")
                user_motorcycle = Motorcycle(user_id=user.id, marke="Honda", modell="CB500")
                db.session.add_all([admin_motorcycle, user_motorcycle])
                db.session.flush()
                db.session.add(
                    ServiceEntry(
                        user_id=user.id,
                        motorrad_id=user_motorcycle.id,
                        datum=date(2026, 5, 24),
                        kategorie="Wartung",
                    )
                )
                db.session.add(
                    ServiceChecklist(
                        user_id=user.id,
                        motorrad_id=user_motorcycle.id,
                        titel="Jahresservice",
                        is_template=True,
                    )
                )
                db.session.commit()
                admin_id = admin.id
                user_motorcycle_id = user_motorcycle.id

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, admin_id)
                session["_fresh"] = True

            index_response = client.get("/")
            new_motorcycle_response = client.get("/motorrad/neu")
            users_response = client.get("/admin/users")
            settings_response = client.get("/einstellungen")

            self.assertEqual(index_response.status_code, 200)
            self.assertIn(b"Garage", index_response.data)
            self.assertIn(b"R80", index_response.data)
            self.assertNotIn(b"CB500", index_response.data)
            self.assertIn(b"Profil", index_response.data)
            self.assertNotIn(b"Technik", index_response.data)
            self.assertIn(b"Nutzerverwaltung", settings_response.data)
            self.assertEqual(client.get(f"/motorrad/{user_motorcycle_id}").status_code, 403)
            self.assertEqual(new_motorcycle_response.status_code, 200)
            self.assertIn(b"Motorrad anlegen", new_motorcycle_response.data)
            self.assertEqual(users_response.status_code, 200)
            self.assertIn(b"Admin", users_response.data)
            self.assertIn(b"rider@example.com", users_response.data)
            self.assertIn(b"1 Maschinen", users_response.data)
            self.assertIn(b"Sicherungsort", settings_response.data)
            self.assertNotIn(b"Speicherplatz", settings_response.data)
            self.assertNotIn(b"Administration", settings_response.data)
            self.assertIn(b"Vorlagen", settings_response.data)
            self.assertIn(b"Checklisten", settings_response.data)
            self.assertIn(b"Datenblatt", settings_response.data)
            self.assertIn(b"Import", settings_response.data)
            self.assertIn(b"CSV-Vorlage", settings_response.data)
            self.assertNotIn("Datenblatt öffnen".encode("utf-8"), settings_response.data)
            self.assertNotIn(b"Checkliste anlegen", settings_response.data)
            self.assertIn(b"Services", users_response.data)
            self.assertIn(b"Checklisten", users_response.data)
            self.assertIn(b"Speicherplatz", users_response.data)

    def test_template_downloads_match_current_upload_formats(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            with app.app_context():
                user = User(username="rider", email="rider@example.com")
                user.set_password("rider-password")
                db.session.add(user)
                db.session.commit()
                user_id = user.id

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, user_id)
                session["_fresh"] = True

            checklist_response = client.get("/checklisten/csv-vorlage")
            technical_response = client.get("/technik/csv-vorlage")

            self.assertEqual(checklist_response.status_code, 200)
            self.assertEqual(checklist_response.mimetype, "application/zip")
            with zipfile.ZipFile(BytesIO(checklist_response.data)) as archive:
                self.assertEqual(set(archive.namelist()), {"checklisten.csv", "README.txt"})
                checklist_csv = archive.read("checklisten.csv")
                checklist_readme = archive.read("README.txt").decode("utf-8")
                self.assertIn(b"Pruefpunkt;Kommentar", checklist_csv)
                self.assertIn(b"Oelstand pruefen;", checklist_csv)
                self.assertNotIn(b"Motorrad;Titel;km;Intervall", checklist_csv)
                self.assertIn("Datei im ZIP: checklisten.csv", checklist_readme)
                self.assertIn("Punkteliste einlesen", checklist_readme)

            self.assertEqual(technical_response.status_code, 200)
            self.assertEqual(technical_response.mimetype, "application/zip")
            with zipfile.ZipFile(BytesIO(technical_response.data)) as archive:
                self.assertEqual(set(archive.namelist()), {"datenblatt.csv", "README.txt"})
                technical_csv = archive.read("datenblatt.csv")
                technical_readme = archive.read("README.txt").decode("utf-8")
                self.assertIn(b"Kategorie;Eintrag;Wert;Einheit", technical_csv)
                self.assertIn(b"Motor;Hubraum;583;ccm", technical_csv)
                self.assertNotIn(b"Quelle", technical_csv)
                self.assertIn("Datei im ZIP: datenblatt.csv", technical_readme)
                self.assertIn("Einheit", technical_readme)

    def test_csv_checklists_are_grouped_by_interval_in_service_form(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            app.config.update(WTF_CSRF_ENABLED=False)
            with app.app_context():
                user = User(username="rider", email="rider@example.com")
                user.set_password("rider-password")
                db.session.add(user)
                db.session.flush()
                motorcycle = Motorcycle(user_id=user.id, marke="BMW", modell="R80")
                db.session.add(motorcycle)
                db.session.commit()
                user_id = user.id
                motorcycle_id = motorcycle.id

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, user_id)
                session["_fresh"] = True

            csv_text = "\n".join(
                [
                    "Motorrad;Titel;km;Intervall;Position;Pruefpunkt;Kommentar",
                    "BMW R80;Service;10000;12;1;Oelstand pruefen;Motor warm",
                    "BMW R80;Service;10000;12;2;Bremsen pruefen;",
                    "BMW R80;Service;20000;24;1;Ventilspiel pruefen;",
                ]
            )
            import_response = client.post(
                f"/motorrad/{motorcycle_id}/checklisten/import",
                data={"csv_file": (BytesIO(csv_text.encode("utf-8")), "checklisten.csv")},
                content_type="multipart/form-data",
            )

            self.assertEqual(import_response.status_code, 302)
            with app.app_context():
                checklists = ServiceChecklist.query.order_by(ServiceChecklist.intervall_km).all()
                self.assertEqual(len(checklists), 2)
                self.assertEqual([checklist.intervall_km for checklist in checklists], [10000, 20000])
                self.assertEqual([len(checklist.items) for checklist in checklists], [2, 1])

            service_response = client.get(f"/motorrad/{motorcycle_id}/service/neu")
            self.assertEqual(service_response.status_code, 200)
            self.assertIn("10.000 km / 12 Monate".encode("utf-8"), service_response.data)
            self.assertIn("20.000 km / 24 Monate".encode("utf-8"), service_response.data)
            self.assertIn(b'type="checkbox"', service_response.data)
            self.assertIn(b"checklist_erledigt_", service_response.data)
            self.assertIn("Oelstand pruefen".encode("utf-8"), service_response.data)
            self.assertIn("Ventilspiel pruefen".encode("utf-8"), service_response.data)

    def test_checklist_import_adds_points_from_uploaded_list(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            app.config.update(WTF_CSRF_ENABLED=False)
            with app.app_context():
                user = User(username="rider", email="rider@example.com")
                user.set_password("rider-password")
                db.session.add(user)
                db.session.flush()
                motorcycle = Motorcycle(user_id=user.id, marke="BMW", modell="R80")
                db.session.add(motorcycle)
                db.session.commit()
                user_id = user.id
                motorcycle_id = motorcycle.id

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, user_id)
                session["_fresh"] = True

            form_response = client.get(f"/motorrad/{motorcycle_id}/checklisten/neu")
            self.assertEqual(form_response.status_code, 200)
            self.assertEqual(form_response.data.count(b'name="item_text"'), 2)
            self.assertIn(b"data-add-checklist-item", form_response.data)
            self.assertNotIn(b"item_list_file", form_response.data)

            import_form_response = client.get(f"/motorrad/{motorcycle_id}/checklisten/import")
            self.assertEqual(import_form_response.status_code, 200)
            self.assertIn(b"item_list_file", import_form_response.data)
            self.assertNotIn(b"data-add-checklist-item", import_form_response.data)

            item_list = "\n".join(["Oelstand pruefen", "- Bremsen pruefen", "3. Kette schmieren"])
            create_response = client.post(
                f"/motorrad/{motorcycle_id}/checklisten/import",
                data={
                    "motorrad_id": str(motorcycle_id),
                    "titel": "Importierte Punkteliste",
                    "item_list_file": (BytesIO(item_list.encode("utf-8")), "punkte.txt"),
                },
                content_type="multipart/form-data",
            )

            self.assertEqual(create_response.status_code, 302)
            with app.app_context():
                checklist = ServiceChecklist.query.one()
                self.assertEqual(checklist.titel, "Importierte Punkteliste")
                self.assertEqual([item.text for item in checklist.items], [
                    "Oelstand pruefen",
                    "Bremsen pruefen",
                    "Kette schmieren",
                ])

    def test_admin_can_delete_user_data_and_uploads(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            app.config.update(WTF_CSRF_ENABLED=False)
            with app.app_context():
                admin = User.query.filter_by(is_admin=True).one()
                user = User(username="rider", email="rider@example.com")
                user.set_password("rider-password")
                db.session.add(user)
                db.session.flush()
                motorcycle = Motorcycle(user_id=user.id, marke="Honda", modell="CB500")
                db.session.add(motorcycle)
                db.session.flush()
                db.session.add(
                    ServiceEntry(
                        user_id=user.id,
                        motorrad_id=motorcycle.id,
                        datum=date(2026, 5, 22),
                        kategorie="Wartung",
                    )
                )
                db.session.commit()

                admin_id = admin.id
                user_id = user.id
                upload_folder = Path(app.config["UPLOAD_FOLDER"]) / str(motorcycle.id)
                upload_folder.mkdir(parents=True)
                (upload_folder / "beleg.txt").write_text("delete", encoding="utf-8")

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, admin_id)
                session["_fresh"] = True

            response = client.post(f"/admin/users/{user_id}/delete")

            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["Location"], "/admin/users")
            self.assertFalse(upload_folder.exists())
            with app.app_context():
                self.assertIsNone(db.session.get(User, user_id))
                self.assertEqual(Motorcycle.query.count(), 0)
                self.assertEqual(ServiceEntry.query.count(), 0)

    def test_profile_deletion_removes_user_data_and_uploads(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            app.config.update(WTF_CSRF_ENABLED=False)
            with app.app_context():
                user = User(username="delete-me", email="delete-me@example.com")
                user.set_password("delete-me-password")
                db.session.add(user)
                db.session.flush()
                motorcycle = Motorcycle(user_id=user.id, marke="Honda", modell="CB500")
                db.session.add(motorcycle)
                db.session.flush()
                service = ServiceEntry(
                    user_id=user.id,
                    motorrad_id=motorcycle.id,
                    datum=date(2026, 5, 22),
                    kategorie="Wartung",
                )
                checklist = ServiceChecklist(
                    user_id=user.id,
                    motorrad_id=motorcycle.id,
                    titel="Jahresservice",
                )
                db.session.add_all([service, checklist])
                db.session.flush()
                db.session.add(ServiceChecklistItem(checklist_id=checklist.id, text="Oelstand", position=1))
                db.session.commit()

                user_id = user.id
                motorcycle_id = motorcycle.id
                upload_folder = Path(app.config["UPLOAD_FOLDER"]) / str(motorcycle_id)
                upload_folder.mkdir(parents=True)
                (upload_folder / "beleg.txt").write_text("delete", encoding="utf-8")

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, user_id)
                session["_fresh"] = True

            response = client.post("/user/delete", data={"confirmation": "jaloeschen"})

            self.assertEqual(response.status_code, 302)
            self.assertEqual(response.headers["Location"], "/login")
            self.assertFalse(upload_folder.exists())
            with app.app_context():
                self.assertIsNone(db.session.get(User, user_id))
                self.assertEqual(ServiceEntry.query.count(), 0)
                self.assertEqual(ServiceChecklist.query.count(), 0)
                self.assertEqual(ServiceChecklistItem.query.count(), 0)

    def test_motorcycle_gallery_management_updates_primary_image(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            app.config.update(WTF_CSRF_ENABLED=False)
            with app.app_context():
                user = User(username="gallery", email="gallery@example.com")
                user.set_password("gallery-password")
                db.session.add(user)
                db.session.flush()

                motorcycle = Motorcycle(user_id=user.id, marke="BMW", modell="R80")
                db.session.add(motorcycle)
                db.session.flush()

                first_path = f"{motorcycle.id}/images/first.jpg"
                second_path = f"{motorcycle.id}/images/second.jpg"
                upload_root = Path(app.config["UPLOAD_FOLDER"])
                (upload_root / first_path).parent.mkdir(parents=True, exist_ok=True)
                (upload_root / first_path).write_bytes(b"first-image")
                (upload_root / second_path).write_bytes(b"second-image")

                motorcycle.bild = first_path
                first_image = MotorcycleImage(motorcycle_id=motorcycle.id, path=first_path, position=0)
                second_image = MotorcycleImage(motorcycle_id=motorcycle.id, path=second_path, position=1)
                db.session.add_all([first_image, second_image])
                db.session.commit()

                user_id = user.id
                motorcycle_id = motorcycle.id
                second_image_id = second_image.id

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, user_id)
                session["_fresh"] = True

            make_primary_response = client.post(f"/motorrad/{motorcycle_id}/bilder/{second_image_id}/titelbild")

            self.assertEqual(make_primary_response.status_code, 302)
            self.assertEqual(make_primary_response.headers["Location"], f"/motorrad/{motorcycle_id}/bearbeiten")
            with app.app_context():
                updated_motorcycle = db.session.get(Motorcycle, motorcycle_id)
                self.assertEqual(updated_motorcycle.bild, second_path)

            delete_response = client.post(f"/motorrad/{motorcycle_id}/bilder/{second_image_id}/loeschen")

            self.assertEqual(delete_response.status_code, 302)
            self.assertEqual(delete_response.headers["Location"], f"/motorrad/{motorcycle_id}/bearbeiten")
            self.assertFalse((Path(app.config["UPLOAD_FOLDER"]) / second_path).exists())
            with app.app_context():
                updated_motorcycle = db.session.get(Motorcycle, motorcycle_id)
                self.assertEqual(updated_motorcycle.bild, first_path)
                self.assertEqual(MotorcycleImage.query.filter_by(motorcycle_id=motorcycle_id).count(), 1)

    def test_user_export_groups_data_by_motorcycle(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            with app.app_context():
                user = User(username="exporter", email="exporter@example.com")
                user.set_password("exporter-password")
                db.session.add(user)
                db.session.flush()

                motorcycle = Motorcycle(user_id=user.id, marke="Honda", modell="Transalp", bild="1/images/titel.jpg")
                db.session.add(motorcycle)
                db.session.flush()

                db.session.add(
                    MotorcycleImage(
                        motorcycle_id=motorcycle.id,
                        path=f"{motorcycle.id}/images/titel.jpg",
                        original_name="titel.jpg",
                        position=0,
                    )
                )
                db.session.add(
                    ServiceEntry(
                        user_id=user.id,
                        motorrad_id=motorcycle.id,
                        titel="Inspektion",
                        datum=date(2026, 5, 24),
                        kategorie="Wartung",
                        beleg=f"{motorcycle.id}/receipts/rechnung.pdf",
                        beleg_originalname="rechnung.pdf",
                    )
                )
                db.session.add(
                    TechnicalSpec(
                        user_id=user.id,
                        motorrad_id=motorcycle.id,
                        name="Leistung",
                        wert="50",
                        einheit="PS",
                        kategorie="Motor",
                    )
                )
                checklist = ServiceChecklist(
                    user_id=user.id,
                    motorrad_id=motorcycle.id,
                    titel="Frühjahrscheck",
                    is_template=False,
                )
                db.session.add(checklist)
                db.session.flush()
                db.session.add(ServiceChecklistItem(checklist_id=checklist.id, text="Kette prüfen", position=1))
                db.session.commit()

                upload_root = Path(app.config["UPLOAD_FOLDER"])
                image_path = upload_root / f"{motorcycle.id}/images/titel.jpg"
                receipt_path = upload_root / f"{motorcycle.id}/receipts/rechnung.pdf"
                image_path.parent.mkdir(parents=True, exist_ok=True)
                receipt_path.parent.mkdir(parents=True, exist_ok=True)
                image_path.write_bytes(b"image-bytes")
                receipt_path.write_bytes(b"pdf-bytes")
                user_id = user.id

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, user_id)
                session["_fresh"] = True

            response = client.get("/user/export")

            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Content-Disposition"], 'attachment; filename=meineGarage.zip')

            with zipfile.ZipFile(BytesIO(response.data)) as archive:
                names = set(archive.namelist())
                self.assertIn("profil.json", names)
                self.assertIn("Honda_Transalp/zusammenfassung.pdf", names)
                self.assertIn("Honda_Transalp/daten.json", names)
                self.assertIn("Honda_Transalp/bilder/titel.jpg", names)
                self.assertIn("Honda_Transalp/belege/rechnung.pdf", names)

                # Lesbares PDF liegt neben der maschinenlesbaren JSON
                summary_pdf = archive.read("Honda_Transalp/zusammenfassung.pdf")
                self.assertTrue(summary_pdf.startswith(b"%PDF-"))
                self.assertGreater(len(summary_pdf), 1000)

                export_json = json.loads(archive.read("Honda_Transalp/daten.json"))
                self.assertEqual(export_json["motorrad"]["modell"], "Transalp")
                self.assertEqual(len(export_json["bilder"]), 1)
                self.assertEqual(len(export_json["services"]), 1)
                self.assertEqual(len(export_json["technische_daten"]), 1)
                self.assertEqual(len(export_json["checklisten"]), 1)
                self.assertEqual(export_json["checklisten"][0]["items"][0]["text"], "Kette prüfen")

    # --- Ressourcenlimits (Audit 2026-09-17): angemeldete Nutzer duerfen den Pi
    # nicht mit einzelnen Requests in den OOM treiben.

    def test_oversized_image_upload_is_rejected_before_decoding(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            app.config.update(WTF_CSRF_ENABLED=False)
            with app.app_context():
                user = User(username="bomber", email="bomber@example.com")
                user.set_password("bomber-password")
                db.session.add(user)
                db.session.flush()
                motorcycle = Motorcycle(user_id=user.id, marke="Honda", modell="CB500")
                db.session.add(motorcycle)
                db.session.commit()
                user_id = user.id
                motorcycle_id = motorcycle.id

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, user_id)
                session["_fresh"] = True

            # Einfarbiges PNG knapp ueber dem Limit: wenige KB auf der Leitung,
            # wuerde aber dekodiert ~3x MAX_IMAGE_PIXELS Bytes belegen.
            side = int(MAX_IMAGE_PIXELS ** 0.5) + 1
            bomb = BytesIO()
            Image.new("RGB", (side, side), color=(0, 0, 0)).save(bomb, format="PNG", compress_level=9)
            bomb.seek(0)
            self.assertLess(len(bomb.getvalue()), 200 * 1024)

            response = client.post(
                f"/motorrad/{motorcycle_id}/bearbeiten",
                data={"marke": "Honda", "modell": "CB500", "bilder": (bomb, "bomb.png")},
                content_type="multipart/form-data",
            )

            self.assertEqual(response.status_code, 302)
            with app.app_context():
                self.assertEqual(MotorcycleImage.query.count(), 0)
            leftovers = [path for path in Path(app.config["UPLOAD_FOLDER"]).rglob("*") if path.is_file()]
            self.assertEqual(leftovers, [])

    def test_csv_and_item_imports_are_capped(self):
        many_rows = "\n".join(f"Motor;Wert {i};{i};ccm" for i in range(MAX_CSV_ROWS + 100))
        technical = FileStorage(stream=BytesIO(many_rows.encode()), filename="datenblatt.csv")
        self.assertEqual(len(parse_technical_csv(technical)), MAX_CSV_ROWS)

        checklist_rows = "Titel;Pruefpunkt\n" + "\n".join(f"Service;Punkt {i}" for i in range(MAX_CSV_ROWS + 100))
        checklist = FileStorage(stream=BytesIO(checklist_rows.encode()), filename="checklisten.csv")
        self.assertEqual(len(parse_checklist_csv(checklist)), MAX_CSV_ROWS)

        oversized = FileStorage(stream=BytesIO(b"a;b;c\n" * (MAX_CSV_FILE_BYTES // 6 + 10)), filename="gross.csv")
        self.assertEqual(parse_technical_csv(oversized), [])

        many_items = "\n".join(f"- Punkt {i}" for i in range(MAX_CHECKLIST_ITEMS + 50))
        item_file = FileStorage(stream=BytesIO(many_items.encode()), filename="liste.txt")
        self.assertEqual(len(parse_checklist_item_file(item_file)), MAX_CHECKLIST_ITEMS)

    def test_checklist_form_items_are_capped(self):
        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            app.config.update(WTF_CSRF_ENABLED=False)
            with app.app_context():
                user = User(username="lister", email="lister@example.com")
                user.set_password("lister-password")
                db.session.add(user)
                db.session.flush()
                motorcycle = Motorcycle(user_id=user.id, marke="Honda", modell="CB500")
                db.session.add(motorcycle)
                db.session.commit()
                user_id = user.id
                motorcycle_id = motorcycle.id

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, user_id)
                session["_fresh"] = True

            response = client.post(
                f"/motorrad/{motorcycle_id}/checklisten/neu",
                data={
                    "titel": "Riesig",
                    "item_text": [f"Punkt {i}" for i in range(MAX_CHECKLIST_ITEMS + 50)],
                },
            )
            self.assertEqual(response.status_code, 302)
            with app.app_context():
                self.assertEqual(ServiceChecklistItem.query.count(), MAX_CHECKLIST_ITEMS)

    def test_expired_auth_attempt_keys_are_pruned(self):
        from app import auth

        with tempfile.TemporaryDirectory() as tempdir:
            app = self.build_app(tempdir)
            app.config.update(WTF_CSRF_ENABLED=False)
            client = app.test_client()
            for index in range(20):
                client.post("/login", data={"email": f"probe{index}@example.com", "password": "x"})
            self.assertGreaterEqual(len(auth.AUTH_ATTEMPTS), 20)

            with patch("app.auth.monotonic", return_value=auth.monotonic() + auth.AUTH_RATE_LIMIT_WINDOW_SECONDS + 1):
                client.post("/login", data={"email": "later@example.com", "password": "x"})

            self.assertNotIn("probe0@example.com", " ".join(auth.AUTH_ATTEMPTS))
            self.assertLessEqual(len(auth.AUTH_ATTEMPTS), 2)

    def test_default_admin_password_is_flagged_until_changed(self):
        with tempfile.TemporaryDirectory() as tempdir:
            with self.assertLogs("app", level="WARNING") as logs:
                app = self.build_app(tempdir, MOTODB_TRUST_PROXY_HEADERS="true")
            self.assertTrue(any("Default-Passwort" in line for line in logs.output))
            app.config.update(WTF_CSRF_ENABLED=False)
            with app.app_context():
                admin_id = User.query.filter_by(is_admin=True).one().id

            client = app.test_client()
            with client.session_transaction() as session:
                session["_user_id"] = self.session_id(app, admin_id)
                session["_fresh"] = True

            self.assertIn(b"Standard-Passwort", client.get("/").data)

            response = client.post(
                "/account/password",
                data={
                    "current_password": "change-me-please",
                    "password": "ein-eigenes-passwort",
                    "password_confirm": "ein-eigenes-passwort",
                },
            )
            self.assertEqual(response.status_code, 302)
            self.assertNotIn(b"Standard-Passwort", client.get("/").data)

            # Neustart mit geaendertem Passwort: keine Warnung mehr.
            with self.assertNoLogs("app", level="WARNING"):
                restarted = self.build_app(tempdir, MOTODB_TRUST_PROXY_HEADERS="true")
            self.assertEqual(restarted.config.get("MOTODB_DEFAULT_PASSWORD_HASHES", {}), {})


if __name__ == "__main__":
    unittest.main()
