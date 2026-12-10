    await ctx.send(embed=embed, view=RequestView())


# ─────────────────────────────────────────────────────────────
# ✦ Friendly command errors
# ─────────────────────────────────────────────────────────────

@bot.event
async def on_command_error(
    ctx: commands.Context,
    error: commands.CommandError,
) -> None:
    if isinstance(error, commands.CommandNotFound):
        return

    if isinstance(error, commands.NotOwner):
        await ctx.send(
            embed=make_embed(
                "Access restricted",
                "This command is reserved for the bot owner. 💜",
                color=ERROR,
            )
        )
        return

    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(
            embed=make_embed(
                "Missing information",
                f"You're missing `{error.param.name}`. Check the command usage and try again.",
                color=WARNING,
            )
        )
        return

    if isinstance(error, commands.BadArgument):
        await ctx.send(
            embed=make_embed(
                "Couldn't understand that",
                "Please check the user mention / ID and try again.",
                color=WARNING,
            )
        )
        return

    if isinstance(error, commands.NoPrivateMessage):
        await ctx.send(
            embed=make_embed(
                "Server only",
                "This command needs to be used inside a server.",
                color=WARNING,
            )
        )
        return

    if isinstance(error, commands.CheckFailure):
        await ctx.send(
            embed=make_embed(
                "Access restricted",
                "Only the configured bot owner (`OWNER_ID`) can use commands. 💜",
                color=ERROR,
            )
        )
        return

    log.error(
        "Unhandled command error in %s",
        ctx.command.qualified_name if ctx.command else "unknown command",
        exc_info=(type(error), error, error.__traceback__),
    )
    await ctx.send(
        embed=make_embed(
            "Something went wrong",
            "The command couldn't be completed. Check the bot logs for details. 🌸",
            color=ERROR,
        )
    )


# ─────────────────────────────────────────────────────────────
# ✦ Start
# ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    bot.run(TOKEN, log_handler=None)
