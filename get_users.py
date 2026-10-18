from app import app, db, User

with app.app_context():
    users = User.query.all()
    for u in users:
        print(f"User: {u.username}, Email: {u.email}, Roles: {[r.name for r in u.roles]}")
