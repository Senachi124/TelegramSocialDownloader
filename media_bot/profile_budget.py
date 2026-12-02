"""Reserve service-wide quota for one operation in the isolated profile adapter."""
import os
import socket

from .profile_protocol import packet, read


class ProfileBudgetLimited(Exception):
    pass


def reserve(kind, position):
    # The service passes the worker connection only to its trusted native operation.
    with socket.socket(fileno=os.dup(int(os.environ['PROFILE_BUDGET_FD']))) as sock:
        sock.sendall(packet({'budget': kind, 'position': position}))
        with sock.makefile('rb', buffering=0) as stream:
            if read(stream) != {'allow': True}:
                raise ProfileBudgetLimited()

