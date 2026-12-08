"""Import initial, create-only, vers le GitLab interne. Python 3.9+.
Placer a cote de preparer_import_gitlab.py (version corrigee).
Par defaut : simulation locale, sans reseau. --envoyer : controles distants,
puis confirmation explicite avant un commit unique. Aucun ecrasement.
"""
import argparse
import base64
import getpass
import hashlib
import json
from pathlib import Path
import ssl
import sys
import urllib.error
import urllib.parse
import urllib.request
import warnings

BASE = Path(__file__).resolve().parent
SOURCE = BASE / '_import_gitlab' / 'pacifica_migration'
HOST = 'https://gitlab.assurances.group.gca'
PROJECT = 'kawtar.elallali/pacifica_migration'
BRANCH = 'main'
MAX_PAYLOAD = 10 * 1024 * 1024
MAX_FILES = 500


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class API:
    def __init__(self, token, ca=None):
        self.token = token
        ctx = ssl.create_default_context()
        if ca:
            ctx.load_verify_locations(cafile=str(ca))
        self.opener = urllib.request.build_opener(
            NoRedirect(), urllib.request.HTTPSHandler(context=ctx))

    def call(self, endpoint, payload=None):
        url = HOST + '/api/v4/' + endpoint
        data = None if payload is None else encode(payload)
        req = urllib.request.Request(url, data=data, headers={
            'PRIVATE-TOKEN': self.token, 'Accept': 'application/json',
            'Content-Type': 'application/json'},
            method='GET' if data is None else 'POST')
        try:
            with self.opener.open(req, timeout=60) as response:
                value = json.load(response)
                next_page = response.headers.get('X-Next-Page', '')
                return value, next_page
        except urllib.error.HTTPError as exc:
            # Never print server bodies, request headers, or the token.
            raise RuntimeError(f'API GitLab : HTTP {exc.code}. '
                               'Verifier droits, URL, branche et limites internes.') from None
        except urllib.error.URLError:
            raise RuntimeError('Connexion API impossible : verifier reseau, proxy et CA entreprise. '
                               'Ne pas desactiver TLS.') from None


def encode(value):
    return json.dumps(value, ensure_ascii=True, separators=(',', ':')).encode('utf-8')


def blob_id(data):
    return hashlib.sha1(b'blob ' + str(len(data)).encode('ascii') + b'\0' + data).hexdigest()


def collect(source):
    # Reuse exactly the filtering logic already used to produce the copy.
    import preparer_import_gitlab as preparation
    if preparation.special(source):
        raise ValueError('Source liee ou jonction interdite.')
    source = source.resolve(strict=True)
    if not source.is_dir() or not (source / '.gitignore').is_file():
        raise ValueError('La copie filtree doit contenir son .gitignore.')
    if source.name != 'pacifica_migration' or source.parent.name != '_import_gitlab':
        raise ValueError('Utiliser uniquement la copie _import_gitlab/pacifica_migration.')
    rows = preparation.inventory(source)
    excluded = [str(rel) for status, rel, _, _ in rows if status != 'RETENU']
    if excluded:
        raise ValueError('Copie non conforme ; entrees exclues detectees : ' + ', '.join(excluded[:20]))
    files = {}
    total = 0
    for _, rel, _, size in rows:
        path = source / rel
        if any(preparation.special(source / p) for p in [rel, *rel.parents] if p != Path('.')):
            raise ValueError(f'Lien ou jonction : {rel}')
        data = path.read_bytes()
        if len(data) != size:
            raise ValueError(f'Fichier modifie pendant la lecture : {rel}')
        if b'\x00' in data:
            raise ValueError(f'Fichier possiblement binaire : {rel}')
        total += len(data)
        if total > MAX_PAYLOAD or len(files) >= MAX_FILES:
            raise ValueError('Limite locale de taille ou nombre de fichiers depassee.')
        files[rel.as_posix()] = data
    if '.gitignore' not in files:
        raise ValueError('.gitignore absent de la copie retenue.')
    return files


def make_payload(files, remote):
    actions, identical, conflicts = [], [], []
    for path, data in sorted(files.items()):
        if path in remote:
            item = remote[path]
            if item.get('type') == 'blob' and item.get('id') == blob_id(data):
                identical.append(path)
            else:
                conflicts.append(path)
            continue
        # Reject file/directory collisions as well.
        if any(remote.get(parent.as_posix(), {}).get('type') == 'blob'
               for parent in Path(path).parents if parent != Path('.')):
            conflicts.append(path)
            continue
        actions.append({'action': 'create', 'file_path': path,
                        'encoding': 'base64', 'content': base64.b64encode(data).decode('ascii')})
    if conflicts:
        raise ValueError('Aucun envoi : fichiers deja presents et differents / conflits : '
                         + ', '.join(conflicts[:20]))
    payload = {'branch': BRANCH, 'commit_message': 'Initialisation migration SAS Python - Bilan MA MP',
               'actions': actions}
    if len(encode(payload)) > MAX_PAYLOAD:
        raise ValueError('Le commit depasse la limite locale de 10 Mio (JSON encode).')
    return payload, identical


def remote_tree(api):
    project_path = urllib.parse.quote(PROJECT, safe='')
    project, _ = api.call('projects/' + project_path)
    if project.get('path_with_namespace') != PROJECT or project.get('visibility') != 'private':
        raise ValueError('Le projet cible doit correspondre exactement au depot prive attendu.')
    project_id = int(project['id'])
    root = f'projects/{project_id}/repository/'
    branch, _ = api.call(root + 'branches/' + urllib.parse.quote(BRANCH, safe=''))
    if branch.get('name') != BRANCH:
        raise ValueError('Branche main non trouvee.')
    remote = {}
    page = 1
    while True:
        query = urllib.parse.urlencode({'ref': branch['commit']['id'], 'recursive': 'true', 'per_page': 100, 'page': page})
        items, next_page = api.call(root + 'tree?' + query)
        if not isinstance(items, list):
            raise ValueError('Reponse inattendue de GitLab.')
        for item in items:
            remote[item['path']] = item
        if next_page:
            new_page = int(next_page)
            if new_page <= page:
                raise ValueError('Pagination inattendue.')
            page = new_page
        elif len(items) == 100:
            page += 1
        else:
            break
        if page > 100:
            raise ValueError('Depot trop volumineux pour cet import initial.')
    return root, remote, branch['commit']['id']


def send(api, files, confirm=input):
    root, remote, head = remote_tree(api)
    payload, identical = make_payload(files, remote)
    print(f'{len(payload["actions"])} nouveaux fichiers ; {len(identical)} deja identiques.')
    if not payload['actions']:
        print('Rien a importer.')
        return
    print(f'Cible : {HOST}/{PROJECT} | branche : {BRANCH}')
    print('Les fichiers existants ne seront ni modifies ni supprimes.')
    for action in payload['actions']:
        print('CREATE', action['file_path'])
    if confirm('Confirmer revue du contenu, autorisation interne et import : saisir IMPORTER : ') != 'IMPORTER':
        print('Annule. Aucun commit envoye.')
        return
    # Abort if branch changed during the review. Create-only prevents overwrite even in a race.
    branch, _ = api.call(root + 'branches/' + urllib.parse.quote(BRANCH, safe=''))
    if branch['commit']['id'] != head:
        raise ValueError('La branche a change pendant la revue. Relancer la procedure.')
    result, _ = api.call(root + 'commits', payload)
    print('Commit cree :', result.get('id', '(verifier dans GitLab)'))
    print('Verifier le contenu et le commit dans le navigateur avant de cloner.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=SOURCE)
    parser.add_argument('--envoyer', action='store_true')
    parser.add_argument('--ca-file', type=Path, help='CA entreprise approuvee si necessaire')
    args = parser.parse_args()
    files = collect(args.source)
    payload, _ = make_payload(files, {})
    print(f'Source : {args.source}\nCible : {HOST}/{PROJECT} | {BRANCH}')
    for path, data in sorted(files.items()):
        print(f'{len(data):>9} octets  {path}')
    print(f'{len(files)} fichiers ; {len(encode(payload))} octets JSON avant controles distants.')
    print('Le filtrage par chemin ne garantit pas l absence de secrets ou de donnees dans le contenu.')
    if not args.envoyer:
        print('Simulation locale : aucune connexion, aucun envoi.')
        return
    if not sys.stdin.isatty():
        raise ValueError('Lancer dans un terminal interactif (pas de redirection).')
    if input('Dossier verifie et transfert autorise par CAA ? Saisir OUI : ') != 'OUI':
        print('Annule. Aucun acces reseau.')
        return
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        token = getpass.getpass('Jeton GitLab (scope api, saisie masquee) : ').strip()
    if not token:
        raise ValueError('Jeton vide.')
    send(API(token, args.ca_file), files)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, RuntimeError, ImportError, KeyError, getpass.GetPassWarning) as exc:
        print(f'ERREUR : {exc}', file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print('\nInterrompu. Si un envoi avait commence, verifier GitLab avant de relancer.', file=sys.stderr)
        sys.exit(130)
