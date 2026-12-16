from pathlib import Path

def test_required_project_files_exist():
    root=Path(__file__).resolve().parents[1]
    for name in ["Dockerfile","compose.yaml","alembic.ini","README.md","app/main.py","app/models.py"]:
        assert (root/name).is_file()

def test_no_customer_checkout_or_payment_feature():
    root=Path(__file__).resolve().parents[1]
    source=(root/"app/main.py").read_text().lower()
    assert "payment gateway" not in source
    assert "checkout" not in source
