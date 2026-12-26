import sqlalchemy as sa
import db


def test_seed(tmp_path, monkeypatch):
    e = sa.create_engine("sqlite:///" + str(tmp_path / "test.db"))
    monkeypatch.setattr(db, "Session", db.sessionmaker(e))
    db.Base.metadata.create_all(e)
    db.seed()
    db.seed()
    with db.Session() as s:
        assert set(s.scalars(sa.select(db.Workspace.id))) == set(db.SLUGS)
