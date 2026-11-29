# The ED-2 replay server as a container on the FinCube compose network (fincube23_network).
#
# Why: from a container, every new TCP connection to the Mac (host.docker.internal, the Mac's LAN address) stalls
# for seconds now and then under Docker Desktop, with a trivial HTTP server as well as with replay/server.py,
# while container-to-container traffic never does. A stall during the replay makes the observer's WebSocket
# reconnect late and its head polls fail, which the experiment would then measure instead of the fault it injects.
# Running the server on the same network removes the Mac from the path and puts the replay server's clock and the
# observer's clock on the same (Docker VM) clock.
#
# replay/ and ground-truth/ are mounted read-only and the run folder is mounted at /out; the image holds only
# Python 3.9 and the websockets version pinned in requirements.txt. Built by run_series.sh when missing:
#   docker build -t ed2-replay:1 -f experiments/ed2/replay.Dockerfile experiments/ed2
# Record the built image ID before each series: docker inspect --format='{{.Id}}' ed2-replay:1
FROM python:3.9.21-slim@sha256:40007fe18a72a2e7166be350d52dab86b9fe18f2de08e6a38e26422fb247e81e
RUN pip install --no-cache-dir websockets==13.1
WORKDIR /app
ENTRYPOINT ["python", "-u", "/app/replay/server.py"]
