from sqlalchemy import create_engine, text
db_url = "postgresql+psycopg2://dbadmin:Lev1t1cu5v1%3A1@34.21.170.226:5432/opusnexus"
engine = create_engine(db_url)
with engine.connect() as conn:
    result = conn.execute(text("SELECT id, username, email FROM \"user\";"))
    for row in result:
        print(f"ID: {row[0]}, Username: {row[1]}, Email: {row[2]}")
