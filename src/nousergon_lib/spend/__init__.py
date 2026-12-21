"""One spend monitor: a month-to-date dollar figure per line, graded once, published as one document.

``models`` holds the config, the reading and the document; ``meters`` reads each line; ``grade``
decides over or under; ``publish`` stores the document; ``monitor`` runs them, alerts and is the CLI.
"""
