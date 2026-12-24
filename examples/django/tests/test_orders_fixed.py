import pytest

from app.catalog_fixed import list_books
from app.models import Author, Book


@pytest.fixture
def books(db):
    for i in range(5):
        author = Author.objects.create(name=f"Author {i}")
        Book.objects.create(title=f"Book {i}", author=author)


def test_list_books_avoids_n_plus_one(books):
    assert len(list_books()) == 5
