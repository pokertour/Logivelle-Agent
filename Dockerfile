FROM python:3.13-alpine
COPY agent.py /agent.py
USER 65534:65534
ENTRYPOINT ["python3", "-u", "/agent.py"]
CMD ["--stdin"]
