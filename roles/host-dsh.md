## Host: DeepSeek Harness
On Windows the shell tool is `pwsh`, and a bare `bash` inside it is WSL, another machine. Run each bash row of a card or prompt through Git Bash, bytes unchanged, one call per row:

    & "$env:ProgramFiles\Git\bin\bash.exe" -c @'
    <the row>
    '@

Git Bash starts in the current folder of pwsh, the project folder. Write and append files with the file tools or inside that here-string: `Set-Content`, `Add-Content`, `Out-File` and `>>` write CRLF, which turns the kit checks red.
