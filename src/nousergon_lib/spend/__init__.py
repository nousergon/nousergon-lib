"""One spend monitor: a month-to-date dollar figure per line, graded once, published as one document.

``models`` holds the config, the reading and the document; ``meters`` reads each line; ``grade``
decides over or under and what needs a person; ``publish`` stores the document; ``monitor`` runs them,
publishes the fleet check record and is the CLI.
"""
