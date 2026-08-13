from app import app, db
from sqlalchemy import text
with app.app_context():
    try:
        db.session.execute(text('ALTER TABLE "user" ADD COLUMN is_enabled BOOLEAN DEFAULT true'))
    except Exception as e:
        print(e)
    try:
        db.session.execute(text('ALTER TABLE global_settings ADD COLUMN disk_storage_limit_gb INTEGER DEFAULT 5'))
    except Exception as e:
        print(e)
    try:
        db.session.execute(text('ALTER TABLE global_settings ADD COLUMN bulk_threads INTEGER DEFAULT 2'))
    except Exception as e:
        print(e)
    try:
        db.session.execute(text('ALTER TABLE global_settings ADD COLUMN max_failed_login_attempts INTEGER DEFAULT 3'))
    except Exception as e:
        print(e)
    try:
        db.session.execute(text('ALTER TABLE "user" ADD COLUMN email VARCHAR(255) DEFAULT \'\''))
    except Exception as e:
        print(e)
    try:
        db.session.execute(text('ALTER TABLE "user" ADD COLUMN fullname VARCHAR(255) DEFAULT \'\''))
    except Exception as e:
        print(e)
    try:
        db.session.execute(text('ALTER TABLE "user" ADD COLUMN control_panel_position VARCHAR(10) DEFAULT \'right\''))
    except Exception as e:
        print(e)
    db.session.commit()
    try:
        db.session.execute(text('ALTER TABLE model_config ADD COLUMN provider_id INTEGER REFERENCES ai_provider(id)'))
    except Exception as e:
        print(e)
    try:
        db.session.execute(text('ALTER TABLE format_config ADD COLUMN default_ai_model VARCHAR(100)'))
    except Exception as e:
        print(e)
    try:
        db.session.execute(text('ALTER TABLE format_config ADD COLUMN guardrails TEXT'))
    except Exception as e:
        print(e)
    db.session.commit()
