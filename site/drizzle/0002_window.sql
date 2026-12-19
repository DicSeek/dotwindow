CREATE TABLE IF NOT EXISTS window_checks (
 owner TEXT PRIMARY KEY, sid TEXT NOT NULL, phase TEXT NOT NULL,
 until_ms INTEGER NOT NULL, changed TEXT NOT NULL, nonce TEXT NOT NULL,
 sealed TEXT, ref TEXT
);
