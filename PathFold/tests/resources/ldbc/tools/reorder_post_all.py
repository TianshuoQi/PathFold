import duckdb
import sys

input_dir = sys.argv[1]
output_file = sys.argv[2]

print(f"Reading from: {input_dir}")

con = duckdb.connect(database=':memory:', read_only=False)

con.execute(f"""
CREATE TABLE post as SELECT * FROM read_csv_auto('{input_dir}/Post/*.csv', delim='|', columns={'creationDate': 'VARCHAR', 'id': 'BIGINT', 'imageFile': 'VARCHAR',  locationIP: 'VARCHAR', browserUsed: 'VARCHAR', 'language': 'VARCHAR', content: 'VARCHAR', length: 'INTEGER'})
""")

con.execute(f"""
CREATE TABLE creator as SELECT * FROM read_csv_auto('{input_dir}/Post_hasCreator_Person/*.csv', delim='|', columns={'creationDate': 'VARCHAR', 'PostId': 'BIGINT', 'PersonId': 'BIGINT'})
""")

print(f"Post rows: {con.execute('SELECT count(*) FROM post').fetchone()[0]}")
print(f"Creator rows: {con.execute('SELECT count(*) FROM creator').fetchone()[0]}")

con.execute("""
CREATE TABLE reorder as SELECT
    creator.PersonId as "Person.id",
    post.id,
    post.imageFile,
    post.creationDate,
    post.locationIP,
    post.browserUsed,
    post.language,
    post.content,
    post.length
FROM creator
LEFT JOIN
    post
ON creator.PostId = post.id
""")

con.execute(f"""
COPY
(
SELECT
id, imageFile,
creationDate,
locationIP, browserUsed, language, content, length from reorder ORDER BY "Person.id"
)
TO '{output_file}' (FORMAT CSV, DELIMITER '|')
""")

print(f"Output written to: {output_file}")
