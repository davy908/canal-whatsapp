"""A imagem precisa levar todo módulo do serviço: senão ele quebra ao ligar e o Easypanel segue com o antigo."""
import ast
import re
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent


def _copiados() -> set[str]:
    texto = (RAIZ / "Dockerfile").read_text(encoding="utf-8")
    arquivos: set[str] = set()
    for linha in re.findall(r"^COPY (.+)$", texto, flags=re.MULTILINE):
        arquivos.update(parte for parte in linha.split()[:-1] if parte.endswith(".py"))
    return arquivos


def _modulos_locais(inicio: str) -> set[str]:
    vistos: set[str] = set()
    fila = [inicio]
    while fila:
        nome = fila.pop()
        if nome in vistos:
            continue
        vistos.add(nome)
        arvore = ast.parse((RAIZ / f"{nome}.py").read_text(encoding="utf-8"))
        for no in ast.walk(arvore):
            alvos = [no.module] if isinstance(no, ast.ImportFrom) and no.module else []
            if isinstance(no, ast.Import):
                alvos = [a.name for a in no.names]
            fila.extend(a.split(".")[0] for a in alvos if (RAIZ / f"{a.split('.')[0]}.py").exists())
    return {f"{nome}.py" for nome in vistos}


def _liberados_no_dockerignore() -> set[str]:
    """O .dockerignore começa ignorando tudo (*): só chega ao build o que tem linha !arquivo."""
    linhas = (RAIZ / ".dockerignore").read_text(encoding="utf-8").splitlines()
    assert linhas and linhas[0].strip() == "*", "o .dockerignore deixou de ser lista fechada: revise este teste"
    return {linha.strip()[1:] for linha in linhas if linha.strip().startswith("!")}


def test_a_imagem_leva_todo_modulo_que_o_servico_importa():
    faltando = _modulos_locais("app") - _copiados()
    assert not faltando, f"Dockerfile não copia: {sorted(faltando)}"


def test_o_dockerignore_deixa_chegar_ao_build_tudo_que_o_dockerfile_copia():
    barrados = _copiados() - _liberados_no_dockerignore()
    assert not barrados, f".dockerignore barra: {sorted(barrados)}"
