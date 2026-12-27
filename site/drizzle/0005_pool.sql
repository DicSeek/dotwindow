CREATE TABLE channels_pool (
 lane TEXT PRIMARY KEY CHECK(lane GLOB '[A-Z]' AND length(lane)=1), owner TEXT NOT NULL,
 sid TEXT UNIQUE NOT NULL, endpoint TEXT UNIQUE NOT NULL, generation TEXT NOT NULL,
 expires INTEGER NOT NULL, hook TEXT, conversation TEXT UNIQUE,
 passes INTEGER NOT NULL DEFAULT 0, renewed INTEGER NOT NULL DEFAULT 0,
 mid TEXT, ticket TEXT UNIQUE, stage TEXT NOT NULL DEFAULT 'idle',
 kind TEXT, payload TEXT, answer TEXT, updated INTEGER, seen INTEGER DEFAULT 0
);

INSERT INTO channels_pool SELECT * FROM channels;
DROP TABLE channels;
ALTER TABLE channels_pool RENAME TO channels;
