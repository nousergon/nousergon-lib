"""One spend monitor: a month-to-date dollar figure per line, in one document and one check.

``models`` holds the config and the document, ``meters`` reads a line, ``store`` keeps the document,
and ``monitor`` states what each line's reading means to :mod:`nousergon_lib.run_check` and is the CLI.
"""
