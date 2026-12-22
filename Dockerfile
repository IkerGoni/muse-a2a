FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MUSE_HOME=/var/lib/muse-a2a

RUN groupadd --gid 10001 muse \
    && useradd --uid 10001 --gid 10001 --home-dir /var/lib/muse-a2a \
       --shell /usr/sbin/nologin --no-create-home muse \
    && mkdir -p /app /var/lib/muse-a2a \
    && chown 10001:10001 /app /var/lib/muse-a2a \
    && chmod 0700 /var/lib/muse-a2a

WORKDIR /app

COPY pyproject.toml uv.lock LICENSE ./
RUN python -c "import tomllib; from pathlib import Path; lock=tomllib.loads(Path('uv.lock').read_text(encoding='utf-8')); pkgs={p['name']:p for p in lock['package']}; seen=set(); stack=[d['name'] for d in pkgs['muse-a2a']['dependencies']]; exec('while stack:\n n=stack.pop()\n if n in seen: continue\n seen.add(n)\n stack.extend(d[\"name\"] for d in pkgs[n].get(\"dependencies\",[]))'); lines=[f'{n}=={pkgs[n][\"version\"]} '+' '.join(f'--hash={h}' for h in ([w['hash'] for w in pkgs[n].get('wheels',[])]+([pkgs[n]['sdist']['hash']] if 'sdist' in pkgs[n] else []))) for n in sorted(seen)]; Path('/tmp/requirements.txt').write_text('\n'.join(lines)+'\n', encoding='utf-8')" \
    && pip install --no-cache-dir --no-deps --require-hashes -r /tmp/requirements.txt \
    && rm -f /tmp/requirements.txt

COPY bridge.py core.py server.py peer.py local_inbox.py director_inbox.py mcp_client.py peek_runner.py probe.py hook.py demo.py test_core.py test_http.py ./

USER 10001:10001

RUN python -B -m unittest -v test_core test_http

EXPOSE 8788 18787

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD ["python", "-B", "bridge.py", "healthcheck"]

ENTRYPOINT ["python", "-B", "bridge.py"]
CMD ["serve"]
