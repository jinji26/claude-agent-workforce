# Library tab for OrcaSlicer: how to install and test

There are two plugins. Each one is a single file.

- library_test.py: a small check. It adds a "Library Test" tab with a spinning cube.
- library.py: the real Library tab.

Install the test first, then the Library.

## Install a plugin (no typing needed)

1. In Orca, open File > Plugins.
2. Click the small arrow next to "Browse plugins", then click "Install local plugin".
3. Pick the file (library_test.py first, later library.py).
4. Find it in the list and tick its "Activate" box.
5. If Orca asks whether the plugin may run background work, click Yes.
   The Library uses that to read your folders and talk to the printer without freezing Orca.
6. The new tab appears next to Prepare, Preview and Device. If you don't see it, restart Orca.

If "Install local plugin" isn't there: close Orca, copy the plugin's folder
(the "library_test" or "library" folder from the zip) into
%APPDATA%\OrcaSlicer\orca_plugins\
(paste that line into File Explorer's address bar), then open Orca again.

## Test 1: the Library Test tab

Open the Library Test tab. Each check shows Works or Failed.
The one that matters most is "3D drawing (WebGL)": you should see a spinning green cube.
Press "Copy report" and paste the report to Claude.

When you're done, you can remove the test: File > Plugins, right-click Library Tab Test, Delete.

## Test 2: the Library tab

1. Open the Library tab.
2. Choose where your models live. You can create the suggested "3D Prints" folder,
   pick a folder with Browse, or add Downloads or Desktop.
   The Library never moves, renames or deletes your files.
3. Check: thumbnails appear, search works, the star adds a file to Favorites,
   and clicking an STL or 3MF opens a 3D view you can turn with the mouse.
4. Settings: type your printer's address (for example 192.168.0.50) and press Test connection.
   Before ZMOD is installed it will say it can't reach the printer. That's expected.

## If something goes wrong

- File > Plugins, click the plugin, open the Diagnostics tab, and copy what it says.
- Orca also writes a log file to %APPDATA%\OrcaSlicer\log\ (files named python_...log).
