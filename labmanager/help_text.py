"""Help manual text (shown by the console [H] option and the web Help page)."""
from . import __version__, DOCS_URL

HELP = f"""Lab Manager {__version__} - Help
================================================================
Documentation: {DOCS_URL}

Lab Manager has three ways to run:
  python main.py            browser interface on http://127.0.0.1:5000 (this PC only)
  python main.py console    console menu
  python main.py web        browser interface (use --show-console to keep the terminal visible)
  python main.py listener   endpoint agent for lab PCs  (--setup, --status, --stop, --force)

Switching
  Console: press [W] to open the web interface (it opens already signed in).
  Web: the "Open console" button opens the console menu in a new window on this PC.

Where things live
  Workspace  <Desktop>\\Lab Manager\\   venvs, git_repos, lab_manager_backups, reports
  Settings   %APPDATA%\\Lab Manager\\settings.json   (also logs\\ and the device database)
  Keys       %ProgramData%\\LabManager\\lab_secret.json   (encrypted with Windows DPAPI)

Safe by design
  Anything that deletes, moves or stops something first shows a PREVIEW (what, how many,
  how big).  You then confirm, and exactly what you saw is what runs.

Menu guide
  [1] Configure New PC     PLEM is not bundled with this build (see README).
  [2] Storage Operations   sort files by type, or group TV episodes by series.
  [3] Backup               verified zip archives, optional AES password. One folder per line.
  [4] Git                  clone repositories, update them, open Git Bash.
  [5] Virtual environments create, install, list and upgrade packages.
  [6] Network              scan the LAN, message PCs, change the port, run the listener,
                           remote commands (signed, per-PC, time-boxed).
  [7] System checks        environment status; sfc / DISM (needs Administrator).
  [8] Cleanup              biggest folders, temp files (older than N hours), Recycle Bin, large files.
  [9] I/O                  shell, software check, LAN inventory + PDF, keys and identity.
  [L] Logs   [S] Settings   [W] Web interface   [U] Updates   [H] Help   [0] Exit

Security model (what protects what)
  * All network traffic is encrypted and authenticated with a shared secret key.
    Anyone holding that key can ask an agent for PING / INFO and send messages.
  * Shutdown / restart / logout / kill additionally need a SIGNATURE from the
    administrator key, which is unlocked by the operator password. Endpoints only hold the
    public half, so a stolen endpoint cannot issue those commands.
  * Packets expire (clock window in Settings) and can be used only once.

Troubleshooting
  "Port in use"        another program (or listener) owns the UDP port. Use Network > Free the port.
  "No agent response"  check the key is imported on the PC, the firewall rule exists, and both
                       PCs use the same port setting.
  "Clock" rejections   PCs must agree on the time within the SECURITY clock window.
"""
