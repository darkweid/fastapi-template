from collections.abc import Sequence

from sqlalchemy.orm.strategy_options import _AbstractLoad as AbstractLoad  # noqa SLF001

EagerLoad = AbstractLoad
EagerLoadSequence = Sequence[EagerLoad]
