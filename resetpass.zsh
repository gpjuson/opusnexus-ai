./.venv/bin/python -c "
from datetime import datetime
from werkzeug.security import generate_password_hash
from app import app, db, User

with app.app_context():
    u = User.query.filter_by(username='admin').first()  # change 'admin' if needed
    u.password_hash = generate_password_hash('NewPass@123')
    u.failed_login_attempts = 0
    u.password_changed_at = datetime.utcnow()
    db.session.commit()
    print(f'Password reset for {u.username} ({u.email})')
"
