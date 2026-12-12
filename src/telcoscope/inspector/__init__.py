"""Incident inspector: the data and charts behind ``apps/streamlit/app.py``.

``queries`` reads one incident and its surroundings from the database;
``view`` turns them into what the page shows. Keeping both out of the
Streamlit script lets them be tested without a browser.
"""
