"""Local human-review support for duplicate candidates.

Reads one finished matching run (the report CSVs) and records human duplicate decisions. It never contacts
the CRM, never builds a merge request and never changes the matching engine or the merge package.
"""
