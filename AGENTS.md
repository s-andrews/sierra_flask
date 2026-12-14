# Sierra LIMS flask conversion

In the folder ../sierra/ is a codebase for a perl / CGI / MySQL / HTML::Template based DNA sequencing LIMS system.  The purpose of this repository is to port this to more modern frameworks and languages to allow continued development.  The functionality of the system is not changing, just a re-implementation in more maintainable code.

# Technologies

The existing system is based around perl-CGI and the HTML::Template package for HTML output.  The back end uses two MySQL databases - one for the main LIMS and another for looking up budget codes.

In addition to the main LIMS system the FUSE folder contains an implemntation of a FUSE filesystem layer which presents the data from the system as a virtual filesystem.  We are not addressing this part in the first instance - we just want to look a the web application.

## New technologies

In the re-implementation I want the main logic for the web app to be replaced with a flask application.  The URLs do not have to be identical between the old and new version but the routes should generally mimmick the structre of the old perl URLs.

The HTML templates should be replaced by jinja2 equivalents.  The HTML itself can be modernised and the CSS styling can move to using bootstrap CSS rather than the somewhat ad-hoc CSS currently used.  The main layout of the site should remain with a small header containing the logo and login status, a toolbar on the left and most of the screen being main content.

The new code should not use any kind of ORM system and should use bare SQL queries, as in the original system.  The SQL database should not be changed in any way and the SQL queries used should be retained in the new system.

There is some minimal use of javascript for interactive page changes - this can be ported to the new system.  The use of jQuery can be replaced with core javascript if this works effectively.

# Testing and validation
There is a local mysql database running on localhost which you can use to check both the actual database structures used and validate code against real data. The database here is a development copy so data can be added, removed and changed to ensure code is working.

The details of the databases and usernames to access mysql are in the conf/sierra.conf file and should be correct.  You will need to port an equivalent conf file to the new system.

The file handling parts of the system require access to a filesystem which is not available on this server, so you will have to simulate suitable tests for this part.

Pay special attention to the handling of passwords as the hashing used here is non-standard to maintain historical compatibility. Do not update the hashing method used but replicate the existing code.

For python there is a venv in the root of this folder which you can use.  You can install packages as needed without asking.  Record the packages which have been installed in a requirements.txt file.

There is no web server running on this system so you can just validate against localhost. 
