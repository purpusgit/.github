#!/usr/bin/env python3
"""SECRETS-ISOLATION-1 lint (IAC-B01; spec specs ci-git/spec-prod-secrets-off-shared-runners.md).

A production-scoped secret may only be read by a job that runs on a GitHub-hosted runner or on the
trusted-ref runner label `orbit-ci-release`. Any other self-hosted label shares a uid (and usually the
docker group) with pull_request jobs, so a secret there is readable by any branch's code.

Report-only today: exit 0 unless --enforce. It never prints a secret's value (it never sees one): it reads
workflow YAML and reports secret NAMES, job ids and runner labels.

Usage:
  secrets_isolation_lint.py DIR [DIR...]            scan workflow files under each DIR (.github/workflows/*.y*ml)
  secrets_isolation_lint.py --org purpusgit         scan every repo's default-branch workflows (token in GH_TOKEN)
  options: --extra FILE   more production-scoped names, one per line (default .github/prod-secrets.txt if present)
           --format md|tsv   --enforce
"""
import argparse, base64, fnmatch, json, os, re, sys, urllib.request

try:
    import yaml
except ImportError:  # pragma: no cover
    sys.exit('secrets_isolation_lint: PyYAML is required')

TRUSTED_LABELS = {'orbit-ci-release'}
HOSTED_PREFIXES = ('ubuntu-', 'windows-', 'macos-')
PROD_PATTERNS = ('*_PRD', '*_PRD_*', 'PRD_*', '*_PROD', '*_PROD_*', 'PROD_*', 'PLAYSTORE_*', 'ASC_*', 'ORBIT_BOT_PRIVATE_KEY')
SECRET_RE = re.compile(r"secrets\s*(?:\.\s*([A-Za-z_][A-Za-z0-9_]*)|\[\s*['\"]([A-Za-z_][A-Za-z0-9_]*)['\"]\s*\])")


def is_prod(name, extra):
    n = name.upper()
    return n in extra or any(fnmatch.fnmatchcase(n, p) for p in PROD_PATTERNS)


def secret_names(node):
    """Every secrets.X / secrets['X'] referenced anywhere inside a YAML node."""
    return {a or b for a, b in SECRET_RE.findall(json.dumps(node))}


def labels_of(runs_on):
    """(labels, note). note is '' or why the labels are not fully known."""
    if runs_on is None:
        return set(), 'no runs-on'
    if isinstance(runs_on, str):
        return ({runs_on.strip()}, 'expression') if '${{' in runs_on else ({runs_on.strip()}, '')
    if isinstance(runs_on, list):
        ls = {str(x).strip() for x in runs_on}
        return ls, ('expression' if any('${{' in x for x in ls) else '')
    if isinstance(runs_on, dict):
        ls = runs_on.get('labels') or []
        ls = {ls} if isinstance(ls, str) else {str(x) for x in ls}
        if runs_on.get('group'):
            ls.add('group:' + str(runs_on['group']))
        return ls, ''
    return set(), 'unreadable runs-on'


def placement(labels, note):
    """hosted | trusted | shared | unknown."""
    if note == 'no runs-on':
        return 'reusable'
    if labels & TRUSTED_LABELS:
        return 'trusted'
    if note:
        return 'unknown'
    if labels and all(l.startswith(HOSTED_PREFIXES) for l in labels) and 'self-hosted' not in labels:
        return 'hosted'
    return 'shared'


def scan_workflow(repo, path, text, extra):
    """Findings for one workflow file: dicts with repo, path, job, labels, placement, secrets, why."""
    try:
        wf = yaml.safe_load(text) or {}
    except yaml.YAMLError as e:
        return [dict(repo=repo, path=path, job='-', labels='', placement='unknown', secrets='', why=f'YAML error: {type(e).__name__}', kind='finding')]
    if not isinstance(wf, dict):
        return []
    top = secret_names({k: v for k, v in wf.items() if k in ('env', 'defaults')})
    out = []
    for jid, job in (wf.get('jobs') or {}).items():
        if not isinstance(job, dict):
            continue
        names = {n for n in (secret_names(job) | top) if is_prod(n, extra)}
        inherit = job.get('secrets') == 'inherit' and 'uses' in job
        if not names and not inherit:
            continue
        labels, note = labels_of(job.get('runs-on'))
        where = placement(labels, note)
        if where in ('hosted', 'trusted'):
            continue
        if where == 'reusable':
            if names:  # passes named production secrets into a reusable workflow: the callee's runner decides
                why = f"passes production secrets to {job.get('uses')}: check the callee runs hosted or on orbit-ci-release"
            else:
                why = f"`secrets: inherit` to {job.get('uses')}: every secret, production included, reaches the callee"
        elif where == 'unknown':
            why = 'runs-on is an expression: cannot prove the job lands on a hosted or orbit-ci-release runner'
        else:
            why = 'production secret on a shared self-hosted runner'
        out.append(dict(repo=repo, path=path, job=jid, labels=','.join(sorted(labels)), placement=where,
                        secrets=','.join(sorted(names)) or '(inherit)', why=why,
                        kind='note' if (where == 'reusable' and not names) else 'finding'))
    return out


def iter_dir(root):
    repo = os.path.basename(os.path.abspath(root))
    wdir = os.path.join(root, '.github', 'workflows')
    for f in sorted(os.listdir(wdir)) if os.path.isdir(wdir) else []:
        if f.endswith(('.yml', '.yaml')):
            with open(os.path.join(wdir, f), encoding='utf-8') as fh:
                yield repo, f'.github/workflows/{f}', fh.read()


def _get(url, tok):
    req = urllib.request.Request(url, headers={'Authorization': f'Bearer {tok}', 'Accept': 'application/vnd.github+json',
                                               'X-GitHub-Api-Version': '2022-11-28'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def iter_org(org, tok):
    page = 1
    while True:
        repos = _get(f'https://api.github.com/orgs/{org}/repos?per_page=100&page={page}', tok) or []
        if not repos:
            return
        for r in repos:
            if r.get('archived'):
                continue
            ls = _get(f"https://api.github.com/repos/{org}/{r['name']}/contents/.github/workflows?ref={r['default_branch']}", tok)
            for f in ls or []:
                if f.get('type') == 'file' and f['name'].endswith(('.yml', '.yaml')):
                    blob = _get(f['url'], tok)
                    if blob and blob.get('content'):
                        yield r['name'], f['path'], base64.b64decode(blob['content']).decode('utf-8', 'replace')
        page += 1


def load_extra(path):
    if not path or not os.path.exists(path):
        return set()
    with open(path, encoding='utf-8') as fh:
        return {l.strip().upper() for l in fh if l.strip() and not l.lstrip().startswith('#')}


def render(findings, fmt):
    if fmt == 'tsv':
        return '\n'.join('\t'.join(f[k] for k in ('kind', 'repo', 'path', 'job', 'placement', 'labels', 'secrets', 'why')) for f in findings)
    hard = [f for f in findings if f['kind'] == 'finding']
    notes = [f for f in findings if f['kind'] == 'note']

    def table(fs):
        rows = ['| Repo | Workflow | Job | Where | Labels | Secrets | Why |', '|---|---|---|---|---|---|---|']
        return '\n'.join(rows + [f"| {f['repo']} | `{f['path'].split('/')[-1]}` | `{f['job']}` | {f['placement']} | `{f['labels']}` | `{f['secrets']}` | {f['why']} |" for f in fs])
    if not hard:
        out = 'SECRETS-ISOLATION-1: no production-scoped secret runs outside hosted or `orbit-ci-release` runners.'
    else:
        out = f'SECRETS-ISOLATION-1: **{len(hard)} job(s)** read production-scoped secrets outside hosted or `orbit-ci-release` runners.\n\n' + table(hard)
    if notes:
        out += f'\n\n**To review ({len(notes)}):** `secrets: inherit` hands every secret to a reusable workflow; the callee decides where it runs.\n\n' + table(notes)
    return out


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument('dirs', nargs='*')
    ap.add_argument('--org')
    ap.add_argument('--extra', default='.github/prod-secrets.txt')
    ap.add_argument('--format', choices=('md', 'tsv'), default='md')
    ap.add_argument('--enforce', action='store_true')
    a = ap.parse_args(argv)
    extra = load_extra(a.extra)
    if a.org:
        tok = os.environ.get('GH_TOKEN')
        if not tok:
            ap.error('--org needs GH_TOKEN')
        src = iter_org(a.org, tok)
    elif a.dirs:
        src = (x for d in a.dirs for x in iter_dir(d))
    else:
        ap.error('give DIRs or --org')
    findings = [f for repo, path, text in src for f in scan_workflow(repo, path, text, extra)]
    print(render(findings, a.format))
    return 1 if (a.enforce and any(f['kind'] == 'finding' for f in findings)) else 0


if __name__ == '__main__':
    sys.exit(main())
