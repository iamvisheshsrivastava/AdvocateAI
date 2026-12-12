import os
import threading
from contextlib import contextmanager

import psycopg2
from psycopg2 import pool as pg_pool
from dotenv import load_dotenv

load_dotenv()

LEGAL_DEFAULT_ROLE = "client"


_pool = None
_pool_lock = threading.Lock()


def _connect_kwargs() -> dict:
    return {"connect_timeout": int(os.getenv("DB_CONNECT_TIMEOUT", "3"))}


def _raw_connect():
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        return psycopg2.connect(database_url, **_connect_kwargs())

    return psycopg2.connect(
        host=os.getenv("DB_HOST", "localhost"),
        database=os.getenv("DB_NAME", "postgres"),
        user=os.getenv("DB_USER", "postgres"),
        password=os.getenv("DB_PASSWORD", "postgres"),
        port=int(os.getenv("DB_PORT", "5432")),
        **_connect_kwargs(),
    )


def _get_pool():
    global _pool
    if _pool is None:
        with _pool_lock:
            if _pool is None:
                maxconn = int(os.getenv("DB_POOL_MAX", "10"))
                database_url = os.getenv("DATABASE_URL")
                if database_url:
                    _pool = pg_pool.ThreadedConnectionPool(
                        1, maxconn, database_url, **_connect_kwargs()
                    )
                else:
                    _pool = pg_pool.ThreadedConnectionPool(
                        1,
                        maxconn,
                        host=os.getenv("DB_HOST", "localhost"),
                        database=os.getenv("DB_NAME", "postgres"),
                        user=os.getenv("DB_USER", "postgres"),
                        password=os.getenv("DB_PASSWORD", "postgres"),
                        port=int(os.getenv("DB_PORT", "5432")),
                        **_connect_kwargs(),
                    )
    return _pool


class PooledConnection:
    """Proxy around a psycopg2 connection.

    close() (or garbage collection, if a code path forgot to call it, e.g. after
    an exception) rolls back and returns the connection to the pool instead of
    leaking it.
    """

    def __init__(self, conn, pool):
        self._conn = conn
        self._pool = pool

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def __enter__(self):
        self._conn.__enter__()
        return self

    def __exit__(self, exc_type, exc, tb):
        return self._conn.__exit__(exc_type, exc, tb)

    def close(self):
        conn, pool = self._conn, self._pool
        if conn is None:
            return
        self._conn = None
        try:
            if pool is None or conn.closed:
                if not conn.closed:
                    conn.close()
                if pool is not None:
                    pool.putconn(conn, close=True)
                return
            conn.rollback()
            pool.putconn(conn)
        except Exception:
            try:
                pool.putconn(conn, close=True)
            except Exception:
                pass

    def __del__(self):
        try:
            self.close()
        except Exception:
            pass


def get_db_connection():
    """Return a pooled connection; falls back to a direct one if the pool is exhausted."""
    try:
        pool = _get_pool()
        conn = pool.getconn()
    except pg_pool.PoolError:
        return _raw_connect()
    if conn.closed:
        pool.putconn(conn, close=True)
        return _raw_connect()
    return PooledConnection(conn, pool)


@contextmanager
def db_connection():
    """Context manager: commits on success, rolls back on error, always releases."""
    conn = get_db_connection()
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def run_startup_migrations():
    conn = get_db_connection()
    cur = conn.cursor()

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            name TEXT,
            email TEXT UNIQUE,
            password TEXT,
            password_hash TEXT,
            role TEXT DEFAULT 'client' CHECK (role IN ('client', 'lawyer', 'admin')),
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS password TEXT")
    cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS password_hash TEXT")
    cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS role TEXT DEFAULT 'client'")
    cur.execute("UPDATE users SET role = 'client' WHERE role IS NULL")
    cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_tier TEXT DEFAULT 'free'")
    cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS subscription_status TEXT DEFAULT 'inactive'")
    cur.execute("ALTER TABLE users ADD COLUMN IF NOT EXISTS stripe_customer_id TEXT")
    cur.execute("UPDATE users SET subscription_tier = 'free' WHERE subscription_tier IS NULL")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS professionals (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            address TEXT NOT NULL,
            city TEXT,
            rating FLOAT,
            review_count INT,
            category TEXT,
            embedding TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT unique_professional UNIQUE (name, address)
        )
        """
    )
    cur.execute("ALTER TABLE professionals ADD COLUMN IF NOT EXISTS embedding TEXT")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS lawyer_profiles (
            lawyer_id INT PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
            name TEXT NOT NULL,
            city TEXT,
            practice_areas TEXT,
            languages TEXT,
            experience_years INT DEFAULT 0,
            rating FLOAT DEFAULT 0,
            bio TEXT,
            availability_status TEXT DEFAULT 'available',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute("ALTER TABLE lawyer_profiles ADD COLUMN IF NOT EXISTS availability_status TEXT DEFAULT 'available'")
    cur.execute("ALTER TABLE lawyer_profiles ADD COLUMN IF NOT EXISTS response_time_hours FLOAT DEFAULT 0")
    cur.execute("ALTER TABLE lawyer_profiles ADD COLUMN IF NOT EXISTS applications_sent INT DEFAULT 0")
    cur.execute("ALTER TABLE lawyer_profiles ADD COLUMN IF NOT EXISTS cases_accepted INT DEFAULT 0")
    cur.execute("ALTER TABLE lawyer_profiles ADD COLUMN IF NOT EXISTS responsiveness_score FLOAT DEFAULT 0")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS cases (
            case_id SERIAL PRIMARY KEY,
            client_id INT REFERENCES users(id) ON DELETE CASCADE,
            title TEXT NOT NULL,
            description TEXT NOT NULL,
            legal_area TEXT,
            issue_type TEXT,
            ai_summary TEXT,
            urgency TEXT,
            city TEXT,
            is_public BOOLEAN DEFAULT TRUE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            status TEXT DEFAULT 'open' CHECK (status IN ('open', 'closed'))
        )
        """
    )
    cur.execute("ALTER TABLE cases ADD COLUMN IF NOT EXISTS legal_area TEXT")
    cur.execute("ALTER TABLE cases ADD COLUMN IF NOT EXISTS issue_type TEXT")
    cur.execute("ALTER TABLE cases ADD COLUMN IF NOT EXISTS ai_summary TEXT")
    cur.execute("ALTER TABLE cases ADD COLUMN IF NOT EXISTS urgency TEXT")
    cur.execute("ALTER TABLE cases ADD COLUMN IF NOT EXISTS case_brief JSONB DEFAULT '{}'::jsonb")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS case_applications (
            id SERIAL PRIMARY KEY,
            case_id INT REFERENCES cases(case_id) ON DELETE CASCADE,
            lawyer_id INT REFERENCES users(id) ON DELETE CASCADE,
            message TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            status TEXT DEFAULT 'submitted',
            UNIQUE (case_id, lawyer_id)
        )
        """
    )
    cur.execute("ALTER TABLE case_applications ADD COLUMN IF NOT EXISTS status TEXT DEFAULT 'submitted'")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS messages (
            message_id SERIAL PRIMARY KEY,
            sender_id INT REFERENCES users(id) ON DELETE CASCADE,
            receiver_id INT REFERENCES users(id) ON DELETE CASCADE,
            case_id INT REFERENCES cases(case_id) ON DELETE SET NULL,
            content TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS notifications (
            id SERIAL PRIMARY KEY,
            user_id INT REFERENCES users(id) ON DELETE CASCADE,
            message TEXT NOT NULL,
            type TEXT NOT NULL,
            is_read BOOLEAN DEFAULT FALSE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS case_events (
            id SERIAL PRIMARY KEY,
            case_id INT REFERENCES cases(case_id) ON DELETE CASCADE,
            description TEXT NOT NULL,
            event_date DATE NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS case_documents (
            id SERIAL PRIMARY KEY,
            batch_id TEXT NOT NULL,
            user_id INT REFERENCES users(id) ON DELETE SET NULL,
            case_id INT REFERENCES cases(case_id) ON DELETE SET NULL,
            file_name TEXT NOT NULL,
            content_type TEXT,
            page_count INT,
            document_type TEXT,
            legal_area TEXT,
            extracted_text TEXT,
            structured_json JSONB DEFAULT '{}'::jsonb,
            summary TEXT,
            potential_issue TEXT,
            recommended_action TEXT,
            confidence_level TEXT,
            citations JSONB DEFAULT '[]'::jsonb,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS lawyer_availability_slots (
            id SERIAL PRIMARY KEY,
            lawyer_id INT REFERENCES users(id) ON DELETE CASCADE,
            start_time TIMESTAMP NOT NULL,
            end_time TIMESTAMP NOT NULL,
            is_booked BOOLEAN DEFAULT FALSE,
            case_id INT REFERENCES cases(case_id) ON DELETE SET NULL,
            client_id INT REFERENCES users(id) ON DELETE SET NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
        """
    )
    cur.execute("ALTER TABLE lawyer_availability_slots ADD COLUMN IF NOT EXISTS client_id INT REFERENCES users(id) ON DELETE SET NULL")

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS deadline_reminders_sent (
            id SERIAL PRIMARY KEY,
            case_id INT REFERENCES cases(case_id) ON DELETE CASCADE,
            deadline_key TEXT NOT NULL,
            threshold TEXT NOT NULL,
            sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (case_id, deadline_key, threshold)
        )
        """
    )

    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS watchlist (
            id SERIAL PRIMARY KEY,
            user_id INT REFERENCES users(id) ON DELETE CASCADE,
            professional_id INT REFERENCES professionals(id) ON DELETE CASCADE,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (user_id, professional_id)
        )
        """
    )

    cur.execute("CREATE INDEX IF NOT EXISTS idx_case_documents_batch_id ON case_documents(batch_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_case_documents_user_id ON case_documents(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_case_documents_case_id ON case_documents(case_id)")

    cur.execute("CREATE INDEX IF NOT EXISTS idx_professionals_city ON professionals(city)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_professionals_category ON professionals(category)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_watchlist_user ON watchlist(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_watchlist_professional ON watchlist(professional_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cases_status ON cases(status)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cases_legal_area ON cases(legal_area)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cases_city ON cases(city)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cases_client_id ON cases(client_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_case_applications_case_id ON case_applications(case_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_case_applications_lawyer_id ON case_applications(lawyer_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_lawyer_profiles_city ON lawyer_profiles(city)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_lawyer_profiles_lawyer_id ON lawyer_profiles(lawyer_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_case_id ON messages(case_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_messages_receiver_id ON messages(receiver_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_notifications_user_id ON notifications(user_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_notifications_read_state ON notifications(user_id, is_read)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_case_events_case_id ON case_events(case_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_availability_slots_lawyer_id ON lawyer_availability_slots(lawyer_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_availability_slots_is_booked ON lawyer_availability_slots(is_booked)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_deadline_reminders_case_id ON deadline_reminders_sent(case_id)")

    conn.commit()
    cur.close()
    conn.close()
