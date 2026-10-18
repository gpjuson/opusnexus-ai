from sqlalchemy import create_engine
from sqlalchemy import text

db_url = "postgresql+psycopg2://dbadmin:Lev1t1cu5v1%3A1@34.21.170.226:5432/opusnexus"
engine = create_engine(db_url)

with engine.connect() as conn:
    try:
        conn.execute(text("ALTER TABLE format_config ADD COLUMN default_output_filename VARCHAR(255);"))
        conn.commit()
        print("Added default_output_filename")
    except Exception as e:
        print(f"Skipped default_output_filename: {e}")
        
    try:
        conn.execute(text("ALTER TABLE format_config ADD COLUMN default_references JSON;"))
        conn.commit()
        print("Added default_references")
    except Exception as e:
        print(f"Skipped default_references: {e}")

print("Done!")
