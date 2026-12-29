#!/usr/bin/env python3
"""File staged Camera Uploads into Photos By Date in Dropbox and Google Drive.

Part of the PhotoPipelineIngest role (HLT-1, HLT-99). The playbook has already
copied "Camera Uploads" into a local staging folder and uploaded it to Immich.
For each staged file this script works out the capture date, uploads the
staged copy to Google Drive with `rclone copyto`, and only then moves the
original server-side in Dropbox with `rclone moveto`. The file is never
downloaded from Dropbox again.

The Dropbox original is the retry signal, so changing it is always the last
step: if the Drive upload fails, the file is recorded as failed, Dropbox is
left alone, and the next run tries again. If the Drive upload worked but the
Dropbox move failed, the next run finds the Drive copy by MD5 and only does
the move.

Capture date, first match wins:
  1. EXIF DateTimeOriginal, CreateDate, MediaCreateDate (exiftool; QuickTime
     times are converted from UTC)
  2. The Camera Uploads file name, which Dropbox sets to the capture time
     ("2026-10-21 18.32.05.jpg")
  3. The file's modification time. Logged as date_source "modtime", since it
     can be the upload time rather than when the photo was taken.

One target name is used in both places. Names are compared case-insensitively
(Dropbox is case-insensitive; Drive is not, but the two must stay matched).
Dropbox content is compared by Dropbox content hash, Drive content by MD5,
since the two services share no hash type. Drive allows several files with
the same name in one folder, so the Drive index keeps a set of hashes per name.
Trying the name, then name_1, name_2 ...:

  Dropbox      Drive        Result
  free         free         upload to Drive, move in Dropbox
  free         same         move in Dropbox (Drive copy from an earlier run)
  free         different    try the next name
  same         same         delete the source (a duplicate)
  same         free         upload to Drive, then delete the source
  same         different    failed: change nothing, leave it for a person
  different    any          try the next name

An existing Drive file is never overwritten.

Writes a JSON manifest of every file and prints a one-line JSON summary as the
last line of stdout. Exits 2 if any file failed, so the playbook fails the run.

rclone reads its remotes from RCLONE_CONFIG_* environment variables; no config
file is needed.
"""
import argparse
import datetime as dt
import hashlib
import json
import os
import re
import subprocess
import sys

BLOCK_SIZE = 4 * 1024 * 1024
EXIF_TAGS = ("DateTimeOriginal", "CreateDate", "MediaCreateDate")
# "2026-10-21 18.32.05.jpg", "2026-10-21 18.32.05-1.heic", ...
NAME_DATE = re.compile(r"^(\d{4})-(\d{2})-(\d{2}) (\d{2})\.(\d{2})\.(\d{2})")

FREE, SAME, DIFFERENT = "free", "same", "different"


def file_hashes(path):
    """Return (Dropbox content_hash, MD5) from one read of the file.

    Dropbox content_hash is SHA-256 over the SHA-256 of each 4 MiB block.
    """
    dropbox = hashlib.sha256()
    md5 = hashlib.md5()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(BLOCK_SIZE), b""):
            dropbox.update(hashlib.sha256(block).digest())
            md5.update(block)
    return dropbox.hexdigest(), md5.hexdigest()


def plausible(when):
    return when if 1990 <= when.year <= dt.date.today().year + 1 else None


def parse_exif(value):
    # Cameras write "0000:00:00 00:00:00" for unset dates; strptime rejects it.
    if not isinstance(value, str):
        return None
    try:
        return plausible(dt.datetime.strptime(value[:19], "%Y-%m-%d %H:%M:%S"))
    except ValueError:
        return None


def read_exif(staging):
    cmd = ["exiftool", "-json", "-quiet", "-quiet", "-m", "-r",
           "-api", "QuickTimeUTC=1", "-d", "%Y-%m-%d %H:%M:%S"]
    cmd += ["-" + tag for tag in EXIF_TAGS]
    cmd.append(staging)
    result = subprocess.run(cmd, capture_output=True, text=True)
    # exiftool exits 1 when some files carry none of the tags; the JSON is
    # still complete. Anything higher is a real failure.
    if result.returncode not in (0, 1):
        raise RuntimeError(f"exiftool exited {result.returncode}: {result.stderr.strip()}")
    if not result.stdout.strip():
        return {}
    return {os.path.realpath(e["SourceFile"]): e for e in json.loads(result.stdout)}


def capture_date(path, name, exif):
    entry = exif.get(os.path.realpath(path), {})
    for tag in EXIF_TAGS:
        when = parse_exif(entry.get(tag))
        if when:
            return when, tag
    match = NAME_DATE.match(name)
    if match:
        try:
            when = plausible(dt.datetime(*map(int, match.groups())))
            if when:
                return when, "filename"
        except ValueError:
            pass
    return dt.datetime.fromtimestamp(os.path.getmtime(path)), "modtime"


def rclone(*args):
    return subprocess.run(["rclone", *args], capture_output=True, text=True)


def mutate(dry_run, *args):
    """Run an rclone command that changes Dropbox or Drive, unless this is a dry run."""
    if dry_run:
        return
    result = rclone(*args)
    if result.returncode != 0:
        raise RuntimeError(f"rclone {args[0]} exited {result.returncode}: {result.stderr.strip()[-500:]}")


class DestinationIndex:
    """Lowercased name -> set of content hashes, per destination folder, listed once.

    A set because Drive can hold several files with the same name in one folder.
    A file the remote returns no hash for is stored as None, which never matches.
    """

    def __init__(self, hash_type):
        self.hash_type = hash_type
        self.folders = {}

    def get(self, remote_dir):
        if remote_dir not in self.folders:
            result = rclone("lsjson", "--files-only", "--hash", "--hash-type", self.hash_type, remote_dir)
            if result.returncode == 3:  # directory not found: a new day folder
                entries = []
            elif result.returncode != 0:
                raise RuntimeError(f"rclone lsjson {remote_dir} exited {result.returncode}: {result.stderr.strip()[-500:]}")
            else:
                entries = json.loads(result.stdout)
            folder = {}
            for e in entries:
                folder.setdefault(e["Name"].lower(), set()).add((e.get("Hashes") or {}).get(self.hash_type))
            self.folders[remote_dir] = folder
        return self.folders[remote_dir]


def compare(folder, name, content_hash):
    hashes = folder.get(name.lower())
    if hashes is None:
        return FREE
    return SAME if content_hash in hashes else DIFFERENT


def candidate_names(name):
    yield name
    stem, ext = os.path.splitext(name)
    n = 1
    while True:
        yield f"{stem}_{n}{ext}"
        n += 1


def choose_target(name, dropbox_folder, dropbox_hash, gdrive_folder, md5):
    """Pick the first name usable in both places. Returns (name, dropbox_state, gdrive_state)."""
    for candidate in candidate_names(name):
        in_dropbox = compare(dropbox_folder, candidate, dropbox_hash)
        in_gdrive = compare(gdrive_folder, candidate, md5)
        if in_dropbox == DIFFERENT or (in_dropbox == FREE and in_gdrive == DIFFERENT):
            continue
        if in_dropbox == SAME and in_gdrive == DIFFERENT:
            raise RuntimeError(
                f"{candidate} is already in Dropbox with the same content, but Google Drive "
                "has a different file under that name. Nothing was changed; check both copies.")
        return candidate, in_dropbox, in_gdrive


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--staging", required=True, help="local copy of the source folder")
    parser.add_argument("--source", required=True, help='e.g. "dropbox:Camera Uploads"')
    parser.add_argument("--dest", required=True, help='e.g. "dropbox:Photos By Date"')
    parser.add_argument("--gdrive-dest", required=True, help='e.g. "gdrive:Photos By Date"')
    parser.add_argument("--format", default="%Y/%Y_%m/%Y_%m_%d", help="strftime folder layout")
    parser.add_argument("--manifest", required=True, help="path of the JSON manifest to write")
    parser.add_argument("--dry-run", action="store_true", help="plan only; change nothing in Dropbox or Drive")
    args = parser.parse_args()

    started = dt.datetime.now().astimezone().isoformat(timespec="seconds")
    exif = read_exif(args.staging)
    dropbox_index = DestinationIndex("dropbox")
    gdrive_index = DestinationIndex("md5")
    files = []

    for root, dirs, names in os.walk(args.staging):
        dirs.sort()
        for name in sorted(names):
            local = os.path.join(root, name)
            rel = os.path.relpath(local, args.staging).replace(os.sep, "/")
            record = {"source": f"{args.source}/{rel}"}
            try:
                taken, how = capture_date(local, name, exif)
                dropbox_hash, md5 = file_hashes(local)
                folder = taken.strftime(args.format)
                dropbox_dir = f"{args.dest}/{folder}"
                gdrive_dir = f"{args.gdrive_dest}/{folder}"
                record.update(taken=taken.isoformat(timespec="seconds"), date_source=how,
                              dropbox_hash=dropbox_hash, gdrive_md5=md5)
                dropbox_folder = dropbox_index.get(dropbox_dir)
                gdrive_folder = gdrive_index.get(gdrive_dir)
                target, in_dropbox, in_gdrive = choose_target(
                    name, dropbox_folder, dropbox_hash, gdrive_folder, md5)
                record.update(destination=f"{dropbox_dir}/{target}",
                              gdrive_destination=f"{gdrive_dir}/{target}")

                # Google Drive first: the Dropbox original must stay put until
                # the Drive copy exists. rclone checks the MD5 after uploading.
                if in_gdrive == SAME:
                    record["gdrive_action"] = "present"
                else:
                    record["gdrive_action"] = "failed"
                    mutate(args.dry_run, "copyto", local, record["gdrive_destination"])
                    record["gdrive_action"] = "planned" if args.dry_run else "uploaded"
                    gdrive_folder.setdefault(target.lower(), set()).add(md5)

                # Then Dropbox.
                if in_dropbox == SAME:
                    record["action"] = "duplicate_removed"
                    mutate(args.dry_run, "deletefile", record["source"])
                else:
                    record["action"] = "moved"
                    mutate(args.dry_run, "moveto", record["source"], record["destination"])
                    dropbox_folder[target.lower()] = {dropbox_hash}
            except Exception as exc:  # one bad file must not stop the rest
                record.update(action="failed", error=str(exc))
            files.append(record)

    def count(key, value):
        return sum(1 for f in files if f.get(key) == value)

    summary = {
        "started": started,
        "dry_run": args.dry_run,
        "files": len(files),
        **{action: count("action", action) for action in ("moved", "duplicate_removed", "failed")},
        **{f"gdrive_{action}": count("gdrive_action", action)
           for action in ("uploaded", "planned", "present", "failed")},
        "date_from_filename": count("date_source", "filename"),
        "date_from_modtime": count("date_source", "modtime"),
        "manifest": args.manifest,
    }

    tmp = args.manifest + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump({"summary": summary, "files": files}, fh, indent=2)
    os.replace(tmp, args.manifest)

    for f in files:
        if f.get("action") == "failed":
            print(f"FAILED {f['source']}: {f['error']}", file=sys.stderr)
    print(json.dumps(summary))
    return 2 if summary["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
