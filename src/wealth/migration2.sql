CREATE TABLE snapshot(account TEXT NOT NULL,day TEXT NOT NULL,revision INTEGER NOT NULL,known TEXT NOT NULL,received TEXT NOT NULL,digest TEXT NOT NULL,body TEXT NOT NULL,PRIMARY KEY(account,day,revision));
PRAGMA user_version=2;
