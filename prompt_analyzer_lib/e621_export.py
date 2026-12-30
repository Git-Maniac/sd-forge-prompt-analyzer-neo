# The database export of e621: all tags, aliases and implications as files that e621 makes every day
# (https://e621.net/db_export/). They are downloaded and put into a local SQLite file, so most questions about e621
# need no request to the site (e621 allows only about 2 requests per second).
#
# Nothing is sent to the site, the files are only downloaded (together about 41 MB).
# The export has no related tags and no numbers of posts with two tags, these are still asked online (see tag_lookup.py).
# No extra packages are needed (only what comes with Python).

import contextlib
import csv
import gzip
import os
import sqlite3
import tempfile
import time
import urllib.request
from pathlib import Path

# The folder of the export files. It is the default of the setting "e621 Export URL". The only place where the
# address is written.
DEFAULT_EXPORT_URL = "https://static1.e621.net/data/db_export"

# The address that is used now. It starts as the default, set_export_url() changes it.
export_url = DEFAULT_EXPORT_URL

# The local database, next to the tag cache
EXTENSION_FOLDER = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATABASE_FILE = os.path.join(EXTENSION_FOLDER, "cache", "e621_export.sqlite")

# One entry for every file of the export. The name is the name of the file and of the table in the database.
#   columns  the columns that are taken from the file (the others are not needed)
#   create   the commands that make the table (the index makes a search fast)
EXPORT_TABLES = {
    "tags": {
        "columns": ["name", "category", "post_count"],
        "create": ["CREATE TABLE tags (name TEXT PRIMARY KEY, category INTEGER, post_count INTEGER) WITHOUT ROWID"],
    },
    "tag_aliases": {
        "columns": ["antecedent_name", "consequent_name"],
        "create": [
            "CREATE TABLE tag_aliases (antecedent_name TEXT, consequent_name TEXT)",
            "CREATE INDEX alias_from ON tag_aliases (antecedent_name)",
            "CREATE INDEX alias_to ON tag_aliases (consequent_name)",
        ],
    },
    "tag_implications": {
        "columns": ["antecedent_name", "consequent_name"],
        "create": [
            "CREATE TABLE tag_implications (antecedent_name TEXT, consequent_name TEXT)",
            "CREATE INDEX implication_from ON tag_implications (antecedent_name)",
        ],
    },
}

# How many bytes are downloaded and how many rows are written between two messages for the progress bar
DOWNLOAD_BLOCK = 1024 * 1024
ROWS_PER_BLOCK = 100000


# ---------------------------------------------------------------------------
# Download
# ---------------------------------------------------------------------------

# Sets the address of the export (from the settings). An empty address, or one that does not start
# with http:// or https://, is not used: the default address is taken instead.
def set_export_url(url):
    global export_url
    url = str(url or "").strip().rstrip("/")

    if not url.lower().startswith(("http://", "https://")):
        url = DEFAULT_EXPORT_URL

    export_url = url


# True if the address of the export is the default one
def url_is_default():
    return export_url == DEFAULT_EXPORT_URL

# True if the database is there
def is_available():
    return os.path.isfile(DATABASE_FILE)


# True if the database is missing or too old. max_age_days = 0 means: it never gets too old.
def is_outdated(max_age_days):
    if not is_available():
        return True
    if max_age_days <= 0:
        return False

    age_days = (time.time() - os.path.getmtime(DATABASE_FILE)) / 86400
    return age_days > max_age_days


# Downloads one file into "path". A generator: it gives the number of megabytes that are already there.
def download_file(url, path, user_agent):
    request = urllib.request.Request(url, headers={"User-Agent": user_agent})

    with urllib.request.urlopen(request, timeout=60) as response, open(path, "wb") as file:
        size = 0
        while True:
            block = response.read(DOWNLOAD_BLOCK)
            if not block:
                break
            file.write(block)
            size += len(block)
            yield size // (1024 * 1024)


# Copies one downloaded file into its table. A generator: it gives the number of rows that are already written.
def fill_table(database, table, path):
    columns = EXPORT_TABLES[table]["columns"]
    for command in EXPORT_TABLES[table]["create"]:
        database.execute(command)

    # one "?" for every column
    places = ", ".join("?" for _column in columns)
    insert = f"INSERT OR REPLACE INTO {table} VALUES ({places})"

    with gzip.open(path, "rt", encoding="utf-8", newline="") as file:
        block = []
        count = 0
        for row in csv.DictReader(file):
            # aliases and implications have a status, only the active ones count ("deleted" and "pending" do not)
            if row.get("status", "active") != "active":
                continue
            # A tag with 0 posts is left out: the site does not give it either, so for both it is "not found".
            # This is important for old names like "drill_hair": only then the alias (the new name) is shown.
            if table == "tags" and int(row["post_count"]) <= 0:
                continue

            block.append([row[column] for column in columns])
            if len(block) == ROWS_PER_BLOCK:
                database.executemany(insert, block)
                count += len(block)
                block = []
                yield count

        database.executemany(insert, block)


# Downloads the export and builds the database. A generator, so the page can show a bar:
# it gives (step, number of steps, text). A problem raises an error, and the old database stays as it is.
def update(user_agent):
    cache_folder = os.path.dirname(DATABASE_FILE)
    os.makedirs(cache_folder, exist_ok=True)
    steps = 2 * len(EXPORT_TABLES)
    step = 0

    # Everything is made in a temporary folder that is deleted at the end (also after "Stop" or an error).
    # Only a complete database is moved to its place.
    with tempfile.TemporaryDirectory(dir=cache_folder, prefix="e621_download_", ignore_cleanup_errors=True) as folder:
        for table in EXPORT_TABLES:
            step += 1
            yield step, steps, f"Downloading the e621 tag list: {table}.csv.gz ..."
            path = os.path.join(folder, f"{table}.csv.gz")
            for megabytes in download_file(f"{export_url}/{table}.csv.gz", path, user_agent):
                yield step, steps, f"Downloading the e621 tag list: {table}.csv.gz, {megabytes} MB"

        new_database = os.path.join(folder, "e621_export.sqlite")
        with contextlib.closing(sqlite3.connect(new_database, check_same_thread=False)) as database:
            # check_same_thread=False: Gradio can run every step of a generator in another thread
            for table in EXPORT_TABLES:
                step += 1
                yield step, steps, f"Reading the e621 tag list: {table} ..."
                for count in fill_table(database, table, os.path.join(folder, f"{table}.csv.gz")):
                    yield step, steps, f"Reading the e621 tag list: {table}, {count:,} rows"
            database.commit()

        os.replace(new_database, DATABASE_FILE)


# ---------------------------------------------------------------------------
# Questions to the database
# ---------------------------------------------------------------------------

# Runs one question and gives the rows. Every question opens its own connection, because the questions come from
# different threads. "mode=ro" only reads: a missing file is an error and no empty file is made.
def ask(question, values):
    address = Path(DATABASE_FILE).as_uri() + "?mode=ro"

    with contextlib.closing(sqlite3.connect(address, uri=True)) as database:
        return database.execute(question, values).fetchall()


# Gives the entry of a tag like the site does ({"name", "category", "post_count"}), or None
def get_tag(name):
    rows = ask("SELECT category, post_count FROM tags WHERE name = ?", (name,))
    if not rows:
        return None

    category, post_count = rows[0]
    return {"name": name, "category": category, "post_count": post_count}


# Gives the posts of several tags as a dictionary {name: posts}
def get_post_counts(names):
    places = ", ".join("?" for _name in names)
    return dict(ask(f"SELECT name, post_count FROM tags WHERE name IN ({places})", names))


# Gives the name that replaces this tag, or None
def get_alias(name):
    rows = ask("SELECT consequent_name FROM tag_aliases WHERE antecedent_name = ?", (name,))
    return rows[0][0] if rows else None


# Gives the names that are replaced by this tag
def get_reverse_aliases(name):
    rows = ask("SELECT antecedent_name FROM tag_aliases WHERE consequent_name = ? ORDER BY antecedent_name", (name,))
    return [row[0] for row in rows]


# Gives the tags that this tag implies
def get_implications(name):
    rows = ask("SELECT consequent_name FROM tag_implications WHERE antecedent_name = ? ORDER BY consequent_name", (name,))
    return [row[0] for row in rows]
