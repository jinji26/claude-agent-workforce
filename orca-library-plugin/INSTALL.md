# Library tab for OrcaSlicer: how to install and test

There are two plugins. Each one is a single file.

- library_test.py: a small check. It adds a "Library Test" tab with a spinning cube.
- library.py: the real Library tab.

Install the test first, then the Library.

## What's new in 0.2.0

- Faster scanning, and your file list stays on screen while the Library looks for new files.
- Big models load safely. Closing the 3D view (Close or Esc) stops a slow load.
  Very big STL files show a simplified preview.
- Cards show each model's size in mm (after its thumbnail or 3D view has been drawn once).
- Recently printed shows the printer's own pictures, and "Show in library" opens the
  matching file from your folders.
- Send to printer, Send & print and Print again. A print only starts after you click
  "Start print" in a pop-up, and only when the printer is idle.
- Optional Moonraker API key in Settings, for printers that have a login turned on.
- Press / or Ctrl+F to search. Esc closes pop-ups and the 3D view, or clears the search.
- OneDrive files that are only in the cloud get a "cloud" badge instead of being downloaded.

## Upgrading from 0.1.0

Install the new library.py the same way as before (see below), then restart Orca.
Your folders, favorites and settings are kept. Settings shows "Library 0.2.0" at the bottom when the new one is running.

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
4. Settings: type your printer's address (for example 192.168.0.50), press Save, then Test connection.
   Before ZMOD is installed it will say it can't reach the printer. That's expected.

## Sending prints to the printer

This needs ZMOD on the printer and the printer's address in Settings.
The buttons only show for G-code files (slice the model in Orca first).

- Open a G-code file in the Library. You'll see two buttons:
  - Send to printer: copies the file to the printer. Nothing prints.
  - Send & print: copies the file, then asks "Start printing ... now?".
- In Recently printed, Print again reprints a file that is still on the printer.

How it keeps you safe:

- It always asks first. A print only starts when you click "Start print" in the pop-up.
  Cancel (or Esc) stops it.
- The buttons are greyed out while the printer is printing or paused. Just before starting,
  the Library checks again that the printer is idle; if it isn't, nothing starts.
- It never retries on its own. If the printer doesn't answer in time, the Library says so.
  Check the Printer page before trying again.
- It only reads your files. It never changes or deletes them.

If it says the printer asked for a password or API key: you (or a guide you followed)
turned on a login for Moonraker. Copy the API key from the printer's web page settings,
then in the Library open Settings, paste it into "Moonraker API key" under Printer, and click Save key.
Most ZMOD setups don't need a key, so leave it empty if you never turned a login on.

## Tip: "Open in Orca" opens a second Orca window

Turn on Orca's single-instance option once: open Preferences (press Ctrl+P, or use the menu at the top left), and on the
General page tick "Allow only one OrcaSlicer instance". Files then open in the Orca
you already have open.

## If something goes wrong

- File > Plugins, click the plugin, open the Diagnostics tab, and copy what it says.
- Orca also writes a log file to %APPDATA%\OrcaSlicer\log\ (files named python_...log).
