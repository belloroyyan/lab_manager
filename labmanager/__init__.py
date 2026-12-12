"""Lab Manager: an administration toolkit for computer labs.

Layout (see CHANGES.md for the reasoning):

    services/   business logic. Never calls input()/print()/sleep() for UX.
    cli/        console front-end (menus, prompts, colours).
    web/        Flask front-end.
    protocol.py, identity.py, transport.py   the secure agent protocol.
"""

__version__ = "3.2.1"   # the APP version; the wire protocol has its own number in protocol.py
APP_NAME = "Lab Manager"
GITHUB_REPO = "belloroyyan/lab_manager"
RELEASES_URL = "https://belloroyyan.github.io/lab_manager#downloads"
DOCS_URL = "https://labmanager-docs.vercel.app"
