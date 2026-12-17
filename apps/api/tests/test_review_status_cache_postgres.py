"""The cache signature moves on every change here that can change a review answer (real PostgreSQL)."""
import os
import uuid

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker

pytestmark = pytest.mark.skipif(not os.getenv('ITERATIONS_TEST_DATABASE_URL'), reason='opt-in local PostgreSQL check')


def test_signature_changes_on_versions_and_comments():
    from apps.api.database import Base
    from apps.api.models import User, Project, Folder, Asset, AssetVersion
    from apps.api.models.asset import ProcessingStatus, AssetType
    from apps.api.models.comment import Comment
    from apps.api.services.review_status_cache import asset_activity
    admin = create_engine(os.environ['ITERATIONS_TEST_DATABASE_URL'])
    schema = 'review_cache_' + uuid.uuid4().hex
    with admin.begin() as conn:
        conn.execute(text(f'CREATE SCHEMA {schema}'))
    engine = create_engine(os.environ['ITERATIONS_TEST_DATABASE_URL'], connect_args={'options': f'-csearch_path={schema}'})
    try:
        Base.metadata.create_all(engine)
        with sessionmaker(bind=engine)() as db:
            owner = User(email='o@example.test', name='O'); db.add(owner); db.flush()
            project = Project(name='Brand', created_by=owner.id); db.add(project); db.flush()
            folder = Folder(name='Hand in', project_id=project.id, created_by=owner.id); db.add(folder); db.flush()
            asset = Asset(name='Hook1', project_id=project.id, folder_id=folder.id, created_by=owner.id, asset_type=AssetType.video); db.add(asset); db.flush()
            v1 = AssetVersion(asset_id=asset.id, version_number=1, processing_status=ProcessingStatus.ready, created_by=owner.id); db.add(v1); db.commit()

            def sig():
                db.expire_all()
                s, last, current = asset_activity(db, [asset.id])[str(asset.id)]
                return s, last, current
            s0, last0, cur0 = sig()
            assert cur0 == str(v1.id) and last0 is not None
            c = Comment(asset_id=asset.id, version_id=v1.id, author_id=owner.id, body='Must fix: logo'); db.add(c); db.commit()
            s1 = sig()[0]; assert s1 != s0
            c.resolved = True; db.commit()
            s2 = sig()[0]; assert s2 != s1
            from datetime import datetime, timezone
            c.deleted_at = datetime.now(timezone.utc); db.commit()
            s3 = sig()[0]; assert s3 != s2
            v2 = AssetVersion(asset_id=asset.id, version_number=2, processing_status=ProcessingStatus.processing, created_by=owner.id); db.add(v2); db.commit()
            s4, _, cur4 = sig(); assert s4 != s3 and cur4 == str(v2.id)
            v2.processing_status = ProcessingStatus.ready; db.commit()
            assert sig()[0] != s4
            assert sig()[0] == sig()[0]  # stable when nothing changes
    finally:
        engine.dispose()
        with admin.begin() as conn:
            conn.execute(text(f'DROP SCHEMA {schema} CASCADE'))
