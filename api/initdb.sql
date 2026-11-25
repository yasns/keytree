-- Local development only. Runs once, when the compose db volume is first created.
CREATE ROLE keytree_app NOLOGIN;
CREATE USER keytree_api PASSWORD 'keytree_api' IN ROLE keytree_app;
