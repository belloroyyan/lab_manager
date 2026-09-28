try:
    import sys, os
    import colorama, time, ctypes
    from pathlib import Path
    from config import DESKTOP_DIR, IDENTITY_DIR, IDENTITY_FILE, _STANDALONE
    if not DESKTOP_DIR.exists():
        os.mkdir(DESKTOP_DIR)
    if not IDENTITY_DIR.exists():
        os.mkdir(IDENTITY_DIR)
    from ui.menu import display_menu
    from utils.logger import log_manager
    from utils.execute import clear_shell_wi
    from utils.listener import is_admin
    from utils.shell import hide_file
    os.system("title Lab Manager Session")
    PROJECT_ROOT = Path(__file__).parent
    sys.path.append(str(PROJECT_ROOT))
except ImportError as e:
    print(f"\n\n\033[41mFailed to import modules: {e}\033[0m")
    time.sleep(2)
    sys.exit(1)
except (KeyboardInterrupt, EOFError):
    print("\n\n\033[41mProgram interrupted mid-load.\033[0m")
    time.sleep(2)
    sys.exit(1)
except Exception as e:
    print(F"Unexpected load error: {e}")
    time.sleep(4)

def main():
    try:
        if IDENTITY_FILE.exists():
            hide_file(IDENTITY_FILE)
        log_manager.setup_logging()
        logger = log_manager.get_logger("Main")
        logger.info(f"Session launched at {time.ctime()}")
        clear_shell_wi()
        display_menu()
    except (KeyboardInterrupt, EOFError):
        print(f"\n\n{colorama.Fore.RED}    Cancelling process...{colorama.Style.RESET_ALL}")
        logger.critical(f"Forceful exit at {time.ctime()}")
        time.sleep(1)
    except Exception as e:
        print(f"\n\n{colorama.Fore.RED}    Unexpected error.{colorama.Style.RESET_ALL}")
        logger.exception(f"Unexpected error in {__name__} : {e}")
        time.sleep(1)
    finally:
        from ui.menu import _EXIT
        if _EXIT:
            logger.info(f"Session ended at {time.ctime()}")  
        hide_file(IDENTITY_FILE)
        if not _EXIT:
            display_menu(boot=False)

if __name__ == "__main__":
    if not _STANDALONE:
        main()
    elif is_admin():
        main()
    else:
        from utils.settings import load_settings
        settings = load_settings()
        if settings.get('SECURITY').get('require_admin_privileges'):
            print("Relaunching as administrator...")
            script_path = os.path.abspath(sys.argv[0])
            admin_args = ""
            logger = log_manager.get_logger("Main")
            logger.info(f"Relaunched application to elevate rights and run system scans.")
            logger.info("ADMIN Terminal Start.")
            ctypes.windll.shell32.ShellExecuteW(None, "runas", script_path, admin_args, None, 1)
            time.sleep(2)
        else:
            main()