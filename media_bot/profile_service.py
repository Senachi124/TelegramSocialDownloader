"""Host systemd entrypoint for ``python -IB -m media_bot.profile_service %i``."""
from .browser.service import main

if __name__ == '__main__':
    main()
