"""
Finance module of the OTA engine — the only writer of money (wallets, holds, the double-entry
journal and its documents) for every channel. See booking.py for the flight money lifecycle,
journal.py for the posting rules, hooks.py for how flight operations call it.
"""
