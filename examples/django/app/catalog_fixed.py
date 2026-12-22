from app.models import Book


def list_books() -> list[str]:
    return [
        f"{book.title} by {book.author.name}"
        for book in Book.objects.select_related("author")
    ]
