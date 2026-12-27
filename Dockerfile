FROM ubuntu:22.04

MAINTAINER Jens Luebeck <jluebeck@ucsd.edu>

#############################################
##      Arguments                          ##
#############################################

ARG AA_USER
ARG AA_GROUP
ARG UID
ARG GID
# ARG ACCOUNT_AUTHENTICATED_LOGIN_REDIRECTS
# ARG GOOGLE_SECRET_KEY
# ARG GLOBUS_SECRET_KEY
# ARG ACCOUNT_DEFAULT_HTTP_PROTOCOL
# ARG SECURE_SSL_REDIRECT
# ARG DB_URI
# ARG S3_FILE_DOWNLOADS
# ARG AWS_PROFILE_NAME
# ARG S3_DOWNLOADS_BUCKET_PATH
# ARG S3_STATIC_FILES

#############################################
##      System updates                     ##
#############################################

RUN apt-get -y update && \
    apt-get -y upgrade && \
    apt-get -y install wget git bzip2 libcurl4-gnutls-dev gcc python3-dev libmysqlclient-dev && \
    apt-get purge && \
    apt-get clean && \
    rm -rf /var/lib/apt/lists/*
ENV LANG C.UTF-8

#############################################
##      Create the config directory        ##
#############################################

RUN mkdir /config

#############################################
##      Install Python                     ##
#############################################

RUN apt-get update && apt-get install -y \
    python3 \
    python3-pip \
    python3-venv

#############################################
##      Create the webapp environment     ##
#############################################

COPY ./requirements.txt /src/requirements.txt
RUN python3 -m venv /opt/venv
RUN /bin/bash -c "source /opt/venv/bin/activate && \
    pip install -r /src/requirements.txt"

#############################################
##      Browser for the Playwright tests   ##
#############################################

# requirements.txt installs pytest-playwright, which is the client library and
# not a browser. Without an actual chromium build the eleven browser-marked
# tests cannot run at all, and before this they came back as errors on any host
# that had never had one installed by hand.
#
# --with-deps is doing real work here: the browser download alone leaves you
# with a binary that will not start. Chromium needs eighteen shared libraries
# that this image does not otherwise carry -- libnss3, libgbm1, libasound2 and
# the rest -- and playwright installs them in the same step.
#
# Measured cost: the dev image went from 2.65 GB to 4.04 GB, so 1.39 GB rather
# than the ~350 MB the browser download alone suggests -- the apt dependencies
# and their package lists are most of the difference. It is carried in the
# production image as well as dev, deliberately: the two are built from this
# one file, and a test
# environment that differs between them is how you get a suite that passes in
# the place nobody is worried about. Verified on dev 2026-08-31, all eleven
# browser tests passing against the container's own server.
RUN /bin/bash -c "source /opt/venv/bin/activate && \
    playwright install --with-deps chromium"

#############################################
##      Set-up working directory           ##
#############################################

WORKDIR /srv/caper/
COPY ./caper/ /srv/caper/
# RUN git clone git@github.com:mesirovlab/caper.git /srv/caper/

#############################################
##      Configure the repository           ##
#############################################

# # Add settings.py to config dir
# RUN cp /caper/settings.py /config/settings.py
# RUN rm /caper/settings.py
# RUN ln -s /srv/config/settings.py /srv/caper/caper/settings.py

# # Add the templates to the config dir
# RUN cp -r /srv/caper/templates /config/
# RUN rm -r /srv/caper/templates
# RUN ln -s /config/templates /srv/caper/templates

# # Add the static files to the config dir
# RUN cp -r /srv/caper/static /config/
# RUN rm -r /srv/caper/static
# RUN ln -s /config/static /srv/caper/static

# These three manage.py steps start Django, and starting Django connects to
# MongoDB, so they need the database named in caper/config.sh to be reachable
# from the build. The servers' builds can reach theirs. docker-compose-dev.yml
# cannot -- its mongodb service does not exist while the image builds -- so it
# sets this to false and runs the steps at container start instead
# (scripts/dev/compose-dev-start.sh). Leave the default for server builds.
ARG MANAGE_PY_AT_BUILD=true
RUN /bin/bash -c "if [ '${MANAGE_PY_AT_BUILD}' != 'true' ]; then exit 0; fi; \
	source /opt/venv/bin/activate && \
	source /srv/caper/config.sh && \
	/srv/caper/manage.py makemigrations"
RUN /bin/bash -c "if [ '${MANAGE_PY_AT_BUILD}' != 'true' ]; then exit 0; fi; \
	source /opt/venv/bin/activate && \
	source /srv/caper/config.sh && \
	/srv/caper/manage.py migrate --run-syncdb"
RUN /bin/bash -c "if [ '${MANAGE_PY_AT_BUILD}' != 'true' ]; then exit 0; fi; \
	source /opt/venv/bin/activate && \
	source /srv/caper/config.sh && \
	/srv/caper/manage.py collectstatic --noinput"


# COPY ./start-server.sh /srv/caper/start-server.sh
# install aws cli, for the architecture the image is built on: aarch64 on the
# servers (as before), x86_64 on most laptops
RUN cd /srv  && \
    apt update && \
    apt install -y unzip curl && \
    curl "https://awscli.amazonaws.com/awscli-exe-linux-$(uname -m).zip" -o "awscliv2.zip" && \
    unzip awscliv2.zip && \
    ./aws/install
#############################################
##      Start the webapp                   ##
#############################################
RUN mkdir -p /srv/logs/
COPY ./run-manage-py.sh /srv/run-manage-py.sh
COPY ./gunicorn_config.py /srv/gunicorn_config.py
RUN apt-get update && apt-get install vim --yes

# Create user if specified
RUN /bin/bash -c "if [[ -z '${UID}' || -z '${AA_USER}' || -z '${GID}' ]] ; \
    then echo 'Running as root'; \
        export AA_USER=root; \
    else echo 'Running as ${UID} ${AA_USER}';  \
        addgroup --gid ${GID} ${AA_GROUP}; \
        useradd -ms /bin/bash -u ${UID} -g ${GID} ${AA_USER}; \
        chown ${AA_USER}:${GID} -R /srv; \
        su - ${AA_USER}; \
    fi"

# Check which user is set
RUN whoami
RUN echo ${AA_USER}
USER ${AA_USER}
RUN whoami

EXPOSE 8000
CMD ["/srv/run-manage-py.sh","&"]
