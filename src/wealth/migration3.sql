CREATE TABLE IF NOT EXISTS obligation_dates(id TEXT PRIMARY KEY REFERENCES obligation(id), effective_on TEXT NOT NULL, paid_on TEXT);
PRAGMA user_version=3;
