# git: Forgejo, the lab's git server

A copy of every GitHub repository of the owner's, as pull mirrors kept in
step every 8 hours, plus repositories that live only here. REST, the same
shape as Gitea's API. api_find("git", "keyword") searches the full API.

What the token may do: read repositories, read and write issues. It cannot
push code, change settings or delete anything. A mirror is read-only by
nature: its issues and pull requests are not mirrored, only the code.

`{owner}` is the account name, from GET /user.

## Endpoints
- GET /user                                  the account the token belongs to
- GET /user/repos?limit=50&page=1            every repository (50 per page at most)
- GET /repos/search?q=text&limit=50          search by name and description
- GET /repos/{owner}/{repo}                  one repository: mirror, private, size, default_branch, updated_at
- GET /repos/{owner}/{repo}/branches
- GET /repos/{owner}/{repo}/commits?sha=main&limit=20&stat=false&files=false
- GET /repos/{owner}/{repo}/git/commits/{sha}
- GET /repos/{owner}/{repo}/compare/{base}...{head}
- GET /repos/{owner}/{repo}/contents/{path}?ref=main     a file (content base64) or a folder listing
- GET /repos/{owner}/{repo}/raw/{path}?ref=main          a file as it is
- GET /repos/{owner}/{repo}/git/trees/{sha}?recursive=true&per_page=1000   every path in a commit
- GET /repos/{owner}/{repo}/issues?state=open&type=issues
- POST /repos/{owner}/{repo}/issues {"title": "...", "body": "..."}
- POST /repos/{owner}/{repo}/issues/{n}/comments {"body": "..."}
- GET /repos/{owner}/{repo}/pulls?state=open

Lists page with `page` and `limit`; the total is in the X-Total-Count header.
An empty repository answers 409 on commits and contents.
