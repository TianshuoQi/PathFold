// Based on ldbc/ldbc_snb_bi neo4j/ddl/indices.cypher.
// IF NOT EXISTS makes this file safe to apply after every BI import.

// Uniqueness constraints (each also creates a backing range index).
CREATE CONSTRAINT IF NOT EXISTS FOR (n:City)         REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT IF NOT EXISTS FOR (n:Comment)      REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT IF NOT EXISTS FOR (n:Country)      REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT IF NOT EXISTS FOR (n:Forum)        REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT IF NOT EXISTS FOR (n:Message)      REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT IF NOT EXISTS FOR (n:Organisation) REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT IF NOT EXISTS FOR (n:Person)       REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT IF NOT EXISTS FOR (n:Post)         REQUIRE n.id IS UNIQUE;
CREATE CONSTRAINT IF NOT EXISTS FOR (n:Tag)          REQUIRE n.id IS UNIQUE;

// Name and firstName indexes.
CREATE INDEX IF NOT EXISTS FOR (n:Country)  ON n.name;
CREATE INDEX IF NOT EXISTS FOR (n:Person)   ON n.firstName;
CREATE INDEX IF NOT EXISTS FOR (n:Tag)      ON n.name;
CREATE INDEX IF NOT EXISTS FOR (n:TagClass) ON n.name;

// Node creationDate indexes.
CREATE INDEX IF NOT EXISTS FOR (n:Message) ON n.creationDate;
CREATE INDEX IF NOT EXISTS FOR (n:Post)    ON n.creationDate;
CREATE INDEX IF NOT EXISTS FOR (n:Forum)   ON n.creationDate;

// Relationship creationDate index.
CREATE INDEX IF NOT EXISTS FOR ()-[e:KNOWS]-() ON e.creationDate;
