CREATE TABLE IF NOT EXISTS window_owner (singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner TEXT NOT NULL);
