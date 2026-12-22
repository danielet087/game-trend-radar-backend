"""One-time: delete the old daily database backups the owner agreed to drop (2026-12-22).

usage: python -m scripts.one_time_prune_backups list|delete

Kept: the newest 30 days (2026-11-23 on) and the first backup of each earlier
month (2026-10-15, 2026-11-01). Those two and 2026-12-22 were downloaded and
restored in full before this was written. Only the releases listed here, by id
and tag, can be deleted; anything unexpected stops the run before the first
one. The owner starts it by hand. Remove this file and its workflow afterwards.
"""
import json
import os
import subprocess
import sys

PREFIX = "radar-storage-v1-"
KEEP = {
    "2026-10-15": 413673453, "2026-11-01": 430074818, "2026-11-23": 454609118, "2026-11-24": 455739138,
    "2026-11-25": 457031014, "2026-11-26": 458412090, "2026-11-27": 459703749, "2026-11-28": 460877650,
    "2026-11-29": 461721324, "2026-11-30": 462521503, "2026-12-01": 463686475, "2026-12-02": 465111006,
    "2026-12-03": 466769317, "2026-12-04": 468079149, "2026-12-05": 469470274, "2026-12-06": 470500620,
    "2026-12-07": 471374627, "2026-12-08": 472633396, "2026-12-09": 474065423, "2026-12-10": 475547119,
    "2026-12-11": 477023366, "2026-12-12": 478551843, "2026-12-13": 479659700, "2026-12-14": 480628596,
    "2026-12-15": 482012447, "2026-12-16": 483597472, "2026-12-17": 485177863, "2026-12-18": 486722508,
    "2026-12-19": 488230438, "2026-12-20": 489282452, "2026-12-21": 490232934, "2026-12-22": 491572022,
}
DELETE = {
    "2026-10-16": 414066723, "2026-10-17": 415185146, "2026-10-18": 415952300, "2026-10-19": 416585822,
    "2026-10-20": 417548837, "2026-10-21": 418664294, "2026-10-22": 419842784, "2026-10-23": 420994509,
    "2026-10-24": 422120370, "2026-10-25": 422876483, "2026-10-26": 423507606, "2026-10-27": 424550337,
    "2026-10-28": 425740448, "2026-10-29": 426892413, "2026-10-30": 428094152, "2026-10-31": 429274597,
    "2026-11-02": 430704472, "2026-11-03": 431748927, "2026-11-04": 433002257, "2026-11-05": 434217789,
    "2026-11-06": 435595096, "2026-11-07": 436774063, "2026-11-08": 437700154, "2026-11-09": 438392149,
    "2026-11-10": 439350067, "2026-11-11": 440667343, "2026-11-12": 441917551, "2026-11-13": 443267439,
    "2026-11-14": 444506454, "2026-11-15": 445455414, "2026-11-16": 446220994, "2026-11-17": 447341627,
    "2026-11-18": 448873220, "2026-11-19": 450304174, "2026-11-20": 451663513, "2026-11-21": 452970138,
    "2026-11-22": 453809409,
}


def gh(*args):
    return subprocess.run(["gh", "api", *args], check=True, capture_output=True, text=True).stdout


def check(releases):
    """The listed releases still present, oldest first; raises unless every kept backup is there and complete."""
    if KEEP.keys() & DELETE.keys():
        raise ValueError("A backup is both kept and deleted")
    found = {release["id"]: release for release in releases}
    for day, identifier in KEEP.items():
        release = found.get(identifier)
        if not release or release["tag_name"] != PREFIX + day or len(release["assets"]) != 3 \
                or any(asset["state"] != "uploaded" for asset in release["assets"]):
            raise ValueError(f"The kept backup {day} is missing or incomplete; nothing deleted")
    chosen = []
    for day, identifier in sorted(DELETE.items()):
        release = found.get(identifier)
        if release is None:
            continue  # Deleted by an earlier run.
        if release["tag_name"] != PREFIX + day:
            raise ValueError(f"Release {identifier} is not the backup of {day}; nothing deleted")
        chosen.append((day, identifier))
    return chosen


def main(action):
    repository = os.environ["GITHUB_REPOSITORY"]
    read = lambda: [json.loads(line) for line in gh("--paginate", f"repos/{repository}/releases?per_page=100",
                    "--jq", ".[] | {id, tag_name, assets: [.assets[] | {name, state}]} | tojson").splitlines()]
    chosen = check(read())
    print(f"Kept: {len(KEEP)}. To delete: {len(chosen)}:", " ".join(day for day, _ in chosen))
    if action == "list":
        return
    for day, identifier in chosen:
        gh("-X", "DELETE", f"repos/{repository}/releases/{identifier}")
        print("Deleted", day)
    if check(read()):
        raise SystemExit("Some listed backups are still there")
    print(f"Done: {len(chosen)} deleted, {len(KEEP)} kept.")


if __name__ == "__main__":
    if len(sys.argv) != 2 or sys.argv[1] not in ("list", "delete"):
        raise SystemExit(__doc__)
    main(sys.argv[1])
