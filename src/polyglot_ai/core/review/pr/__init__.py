"""PR Review: two models review someone else's pull request, and you decide what to say.

``github`` asks GitHub about it, ``snapshot`` fetches it into a private
copy, ``review`` holds the prompts, the quote check and the report, and
``models`` what is kept. ``ui/panels/chat_pr_review.py`` drives them.
Nothing here changes the project, runs the pull request's code or posts.
"""
