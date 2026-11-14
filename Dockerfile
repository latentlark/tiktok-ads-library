# Playwright image: only for the Creative Center fallback mint (local md5 user-sign is the default since Day 2).
# If the fallback is dropped, switch to apify/actor-python:3.13 (much smaller, faster cold start).
FROM apify/actor-python-playwright:3.13
USER myuser
COPY --chown=myuser:myuser requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt
COPY --chown=myuser:myuser . ./
RUN python3 -m compileall -q src/
CMD ["python3", "-m", "src"]
