Takeout Photo Organizer

A Windows desktop app that turns a pile of Google Photos Takeout .zip files into a clean, date-organized photo library, finds duplicates, and merges in photos from another source such as a NAS.

No third-party packages required: it is a single Python file using only the standard library (tkinter for the interface).

Features
Import Takeout archives. Extracts .zip, .tgz, .tar.gz and .tar files and files every photo and video into Library\YYYY\MM\DD.
Accurate dates. Finds each photo's taken date from EXIF (JPEG, HEIC, TIFF/RAW), video metadata (MP4/MOV), Google's .json sidecar files, the filename (e.g. IMG_20210315_...), and finally the file date. The priority order is configurable.
Handles Takeout's quirks. Matches sidecars named photo.jpg.json, photo.jpg.supplemental-metadata.json (including truncated forms), photo(1).jpg → photo.jpg(1).json, photo-edited.jpg → photo.jpg.json, and long truncated filenames.
Skips exact duplicates on import. Takeout repeats photos inside albums; identical copies are only filed once.
Duplicate finder. Finds byte-for-byte identical files anywhere in a folder, auto-selects which copy to keep, and lets you review and override before anything is removed.
Merge from a NAS or other folder. Compares another photo folder against your library by content (not filename), and copies or moves only what you don't already have into the same date structure. Includes a preview mode with a CSV report.
Resumable and safe. Already-imported zips are skipped on re-run. Your original zips are never modified or deleted.
Fast on big libraries. Files are only hashed when another file has the same size, and hashes are cached between runs.
Long paths and network shares. Windows long paths and UNC paths (\\NAS\photos) are supported.
Requirements
Windows 10 or 11
Python 3.9+ (the standard installer includes tkinter; keep "tcl/tk and IDLE" ticked)
Run it
python photo_organizer.py

Or double-click photo_organizer.py if Python is associated with .py files.

Build a standalone .exe

Double-click build_exe.bat, or run:

python -m pip install pyinstaller
python -m PyInstaller --noconfirm --onefile --windowed --name "Takeout Photo Organizer" photo_organizer.py

The app appears in the dist folder.

Getting your Takeout files
Go to Google Takeout and export Google Photos.
Download all the zip files into one folder.
Point the app at that folder.
Usage

Choose your Library folder and Folder structure at the top of the window. These are shared by all three tabs.

1. Import Takeout zips

Select the folder containing your Takeout zips and click Start import.

Archives are extracted into a temporary _Takeout_Staging folder inside your library, filed, and then cleaned up.
Process one zip at a time uses much less disk space. The app offers to turn this on if your drive can't hold everything extracted at once. The small trade-off is that a photo's .json file could be in a different zip from the photo.
Files with no usable date go to _Unknown Date if you enable that option; otherwise the file's modified date is used.
2. Find duplicates

Click Scan for duplicates (it scans the library unless you choose another folder). Each set of identical files is listed with one marked KEEP and the rest marked REMOVE.

Change the auto-keep rule (prefer dated folder, oldest, newest, shortest path, longest path) and click Apply rule.
Double-click a row, or use Toggle selected / Keep selected, to override. One copy of every set is always kept.
Choose what happens to marked files: move to _Duplicates_Quarantine (safest, the default), send to the Recycle Bin, or delete permanently.
Export list (CSV) saves the full list for review.
3. Merge from NAS / other folder

Select the other photo folder and click Run merge.

Anything already in your library (same content, any filename) is skipped.
New files are filed into the library's date folders. Files that would clash by name get a _1, _2 suffix.
Preview only (on by default) copies nothing and just writes merge_report_*.csv into your library folder. Check it first.
Copy leaves the source untouched. Move takes the new files off the source folder.
Synology @eaDir, #recycle and similar system folders are ignored.
Date options
Option	Effect
Which date wins?	EXIF/video metadata first (default), or Google JSON first
JSON time zone	Google stores times in UTC; they are converted to your PC's local time by default, or kept as UTC
Set Date modified	Sets each filed file's modified time to its taken date
Unknown Date folder	Sends files with no date info to _Unknown Date instead of using the file date
Ignore Trash	Skips Takeout's Trash folder
How dates are chosen

For each file, the first valid date found wins:

EXIF or video metadata (default first) and Google's JSON photoTakenTime, in the order you select
A date in the filename (20210315, 2021-03-15, 2021_03_15, etc.)
The file's modified date

Placeholder dates such as 1 Jan 1970, 1980 or 1904 are treated as missing.

Files the app creates
Location	Purpose
Library\_Takeout_Staging	Temporary extraction area (removed after import)
Library\_Duplicates_Quarantine	Where removed duplicates go in quarantine mode
Library\_Unknown Date	Files with no usable date, if enabled
Library\.takeout_organizer_state.json	Remembers which zips were already imported
Library\merge_report_*.csv	Merge reports
%APPDATA%\TakeoutPhotoOrganizer	Settings and the hash cache
Limitations
Only exact duplicates are detected. Resized, edited or re-compressed copies are not matched.
Takeout album folders are flattened into the date structure; album membership is not preserved.
Dates are not written back into EXIF. Files are filed by date and (optionally) get their modified time set.
Embedded dates in PNG and WebP files are not read; they fall back to the JSON, filename or file date.
The Recycle Bin option works for local drives; files on network shares are deleted instead.
Tips
Keep at least as much free space as your zips total, or enable one-zip-at-a-time mode.
Test with a single zip first, and always run a merge in preview mode before the real thing.
Back up before using permanent delete.
License

Add a license of your choice (for example MIT) before publishing.
