import os
from app import app
from models import db

def ensure_sqlite_path():
    uri = app.config.get('SQLALCHEMY_DATABASE_URI')
    if uri and uri.startswith('sqlite:///'):
        db_file = uri.replace('sqlite:///', '')
        db_dir = os.path.dirname(db_file)
        if db_dir and not os.path.isdir(db_dir):
            os.makedirs(db_dir, exist_ok=True)
            print(f"Created database directory: {db_dir}")
        print(f"Target SQLite file: {db_file}")
        return db_file
    return None

if __name__ == '__main__':
    db_file = ensure_sqlite_path()
    with app.app_context():
        try:
            # Create tables if they don't exist
            db.create_all()

            # Add columns introduced after the initial schema to existing databases
            from sqlalchemy import inspect, text
            repo_columns = {col['name'] for col in inspect(db.engine).get_columns('repository')}
            if 'release_mode' not in repo_columns:
                with db.engine.begin() as conn:
                    conn.execute(text("ALTER TABLE repository ADD COLUMN release_mode VARCHAR(10) DEFAULT 'none'"))
                    conn.execute(text("UPDATE repository SET release_mode = 'none' WHERE release_mode IS NULL"))
                print("Added release_mode column to repository table")

            if 'token_mode' not in repo_columns:
                with db.engine.begin() as conn:
                    conn.execute(text("ALTER TABLE repository ADD COLUMN token_mode VARCHAR(10) DEFAULT 'none'"))
                    # Repositories that already have their own token keep using it
                    conn.execute(text("UPDATE repository SET token_mode = CASE WHEN TRIM(COALESCE(github_token, '')) <> '' THEN 'custom' ELSE 'none' END"))
                print("Added token_mode column to repository table")

            user_columns = {col['name'] for col in inspect(db.engine).get_columns('user')}
            if 'accent_color' not in user_columns:
                with db.engine.begin() as conn:
                    conn.execute(text("ALTER TABLE \"user\" ADD COLUMN accent_color VARCHAR(20) DEFAULT 'purple'"))
                    conn.execute(text("UPDATE \"user\" SET accent_color = 'purple' WHERE accent_color IS NULL"))
                print("Added accent_color column to user table")

            if 'github_token' not in user_columns:
                with db.engine.begin() as conn:
                    conn.execute(text("ALTER TABLE \"user\" ADD COLUMN github_token VARCHAR(200)"))
                print("Added github_token column to user table")

            # Update existing users without theme to use dark theme
            from models import User
            users_without_theme = User.query.filter_by(theme=None).all()
            for user in users_without_theme:
                user.theme = 'dark'
            
            if users_without_theme:
                db.session.commit()
                print(f"Updated {len(users_without_theme)} users to use dark theme by default")
            
            print("Database initialized successfully!")
            
            if db_file and os.path.exists(db_file):
                st = os.stat(db_file)
                print(f"Database file created: {db_file} (size {st.st_size} bytes, perms {oct(st.st_mode)[-3:]})")
            elif db_file:
                print(f"Warning: Database file not found yet at {db_file}")
        except Exception as e:
            print(f"Error creating database: {e}")
            raise
