"""Prépare une copie locale pour import manuel dans GitLab. Python 3.9+.
Aucun réseau, aucun Git, aucune installation. Par défaut : inventaire seul.
Sous-ensemble .gitignore : *, ?, **, /, commentaires, ! et règles imbriquées.
Les motifs non pris en charge provoquent un arrêt, pas une inclusion silencieuse.
Les exclusions de sécurité et la liste blanche priment sur les négations.
Les fichiers config/env.json et config/input.json sont éligibles à la copie
si le .gitignore les autorise ; leur contenu doit être vérifié avant import.
"""
import argparse
import csv
from datetime import datetime
from pathlib import Path
import re
import shutil
import stat
import sys

BASE = Path(__file__).resolve().parent
SOURCE = BASE / '04_transcription_sas_python' / 'pacifica_migration'
DESTINATION = BASE / '_import_gitlab' / 'pacifica_migration'
DENY_DIRS = {'.git', '.ssh', '.venv', 'venv', 'env', '__pycache__',
             'local', 'infocentre', '_logs_sas', 'exports', 'rapports',
             '.pytest_cache', '.mypy_cache', '.ruff_cache', '.vscode', '.idea',
             'data', 'donnees', 'credentials', 'secrets', 'logs', 'outputs'}
DENY_FILES = {'sascfg_personal.py', 'credentials.json', 'secrets.json',
              'service_account.json', 'application_default_credentials.json',
              'id_ed25519', 'id_rsa', 'id_ecdsa', 'id_dsa', 'date.sas'}
ALLOW_EXT = {'.py', '.json', '.sas', '.md', '.txt'}
MAX_BYTES = 5 * 1024 * 1024


def special(path):
    info = path.lstat()
    return (stat.S_ISLNK(info.st_mode) or
            bool(getattr(info, 'st_file_attributes', 0) & 0x400))


def compile_glob(pattern):
    # Gitignore glob syntax supported here; reject anything ambiguous.
    if any(c in pattern for c in '\\[]') or '***' in pattern:
        raise ValueError(f'Motif non pris en charge : {pattern!r}')
    parts = pattern.split('/')
    if any(not p or ('**' in p and p != '**') for p in parts):
        raise ValueError(f'Motif non pris en charge : {pattern!r}')
    out = ''
    for i, part in enumerate(parts):
        if part == '**':
            if i == len(parts) - 1:
                out += '.*'
            else:
                out += '(?:[^/]+/)*'
        else:
            out += ''.join('[^/]*' if c == '*' else '[^/]' if c == '?' else re.escape(c)
                           for c in part)
            if i != len(parts) - 1:
                out += '/'
    return re.compile(out, re.IGNORECASE)


def load_rules(directory, relative):
    file = directory / '.gitignore'
    if not file.exists() and not file.is_symlink():
        return []
    if special(file) or not file.is_file():
        raise ValueError(f'.gitignore non ordinaire : {file}')
    rules = []
    for n, line in enumerate(file.read_text(encoding='utf-8-sig').splitlines(), 1):
        if not line.strip() or line.startswith('#'):
            continue
        try:
            if line.endswith(' '):
                raise ValueError('espace final non pris en charge')
            neg = line.startswith('!')
            pattern = line[1:] if neg else line
            dir_only = pattern.endswith('/')
            if dir_only:
                pattern = pattern[:-1]
            anchored = pattern.startswith('/')
            if anchored:
                pattern = pattern[1:]
            basename = not anchored and '/' not in pattern
            regex = compile_glob(pattern)
        except ValueError as exc:
            raise ValueError(f'{file}:{n}: {exc}') from exc
        rules.append((relative, regex, basename, dir_only, neg, f'{relative / ".gitignore"}:{n}'))
    return rules


def ignored(relative, is_dir, rules):
    reason = None
    for base, regex, basename, dir_only, neg, label in rules:
        if dir_only and not is_dir:
            continue
        local = relative.relative_to(base)
        value = local.name if basename else local.as_posix()
        if regex.fullmatch(value):
            reason = None if neg else label
    return reason


def hard_reason(path, relative, is_dir):
    name = path.name.lower()
    if is_dir:
        return 'Dossier interdit par sécurité' if name in DENY_DIRS else None
    if name in DENY_FILES or name.startswith('.env') or name.startswith('id_'):
        return 'Fichier sensible ou autoexec interdit'
    if name != '.gitignore' and path.suffix.lower() not in ALLOW_EXT:
        return 'Extension hors liste blanche'
    if path.stat().st_size > MAX_BYTES:
        return 'Taille supérieure à 5 Mio : revue manuelle'
    return None


def inventory(source):
    rows = []
    def walk(directory, inherited):
        rules = inherited + load_rules(directory, directory.relative_to(source))
        for path in sorted(directory.iterdir(), key=lambda p: p.name.lower()):
            rel = path.relative_to(source)
            if special(path):
                rows.append(('EXCLU', rel, 'Lien symbolique / jonction', ''))
                continue
            is_dir = path.is_dir()
            reason = hard_reason(path, rel, is_dir)
            if not reason:
                rule = ignored(rel, is_dir, rules)
                if rule:
                    reason = f'Règle {rule}'
            if reason:
                rows.append(('EXCLU_DOSSIER' if is_dir else 'EXCLU', rel, reason, ''))
            elif is_dir:
                walk(path, rules)
            elif path.is_file():
                rows.append(('RETENU', rel, 'Revue humaine obligatoire', path.stat().st_size))
            else:
                rows.append(('EXCLU', rel, 'Fichier non ordinaire', ''))
    walk(source, [])
    return rows


def contains(parent, child):
    try:
        child.relative_to(parent)
        return True
    except ValueError:
        return False


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=SOURCE)
    parser.add_argument('--destination', type=Path, default=DESTINATION)
    parser.add_argument('--copier', action='store_true', help='Créer la copie filtrée après inventaire')
    args = parser.parse_args()
    if special(args.source):
        raise ValueError('La source ne doit pas être un lien ou une jonction.')
    source = args.source.resolve(strict=True)
    dest = args.destination.resolve()
    if not source.is_dir() or not (source / '.gitignore').is_file():
        raise ValueError('Le dossier source doit contenir son .gitignore.')
    if contains(source, dest) or contains(dest, source):
        raise ValueError('Source et destination doivent être indépendantes.')
    if args.copier and dest.exists():
        raise FileExistsError(f'Destination déjà existante : {dest}. Choisir un autre dossier.')
    rows = inventory(source)
    kept = [row for row in rows if row[0] == 'RETENU']
    if not any(row[1].as_posix() == '.gitignore' for row in kept):
        raise ValueError('Le .gitignore racine doit être conservé.')
    dest.parent.mkdir(parents=True, exist_ok=True)
    report = dest.parent / f'inventaire_{dest.name}_{datetime.now():%Y%m%d_%H%M%S_%f}.csv'
    with report.open('x', encoding='utf-8-sig', newline='') as fh:
        writer = csv.writer(fh, delimiter=';')
        writer.writerow(['statut', 'chemin_relatif', 'motif', 'octets'])
        writer.writerows((status, rel.as_posix(), reason, size) for status, rel, reason, size in rows)
    print(f'Source : {source}\nInventaire local : {report}')
    print(f'{len(kept)} fichiers retenus ; {len(rows)-len(kept)} entrées exclues (dossiers exclus non parcourus).')
    if not args.copier:
        print('Simulation uniquement. Aucun fichier du projet copié.')
        return
    dest.mkdir(exist_ok=False)
    try:
        for _, rel, _, size in kept:
            src = source / rel
            # Recheck source type, parent links and file size before copying.
            if any(special(source / p) for p in [rel, *rel.parents] if p != Path('.')):
                raise ValueError(f'Lien apparu depuis inventaire : {rel}')
            if not src.is_file() or src.stat().st_size != size:
                raise ValueError(f'Fichier modifié depuis inventaire : {rel}')
            target = dest / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, target)
    except Exception:
        print(f'Copie incomplète : ne pas importer {dest}', file=sys.stderr)
        raise
    print(f'Copie préparée : {dest}')
    print('Relire le contenu des fichiers retenus, notamment JSON, SAS, Python, MD et TXT, avant tout import.')
    print('Aucun transfert réseau effectué. Ne pas importer le CSV inventaire.')


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError) as exc:
        print(f'ERREUR : {exc}', file=sys.stderr)
        sys.exit(1)
