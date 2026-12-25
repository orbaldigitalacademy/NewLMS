            not isinstance(new_password, str)
            or len(new_password) < 12
            or not new_password.strip()
            or len(new_password.encode("utf-8")) > 72
        ):
            raise HTTPException(
                400, "Choose a password of at least 12 characters and at most 72 UTF-8 bytes."
            )
        values["password_hash"] = await run_in_threadpool(hash_password, new_password)
        values["password_changed_at"] = now()
    elif new_password is not None:
        raise HTTPException(400, "Use the password you chose at registration.")
    values["verified_at"] = now()
    unset = {
        key: ""
        for key in (
            "verification_token_hash",
            "verification_token_expires_at",
            "verification_target",
            "verification_dispatch_id",
            "verification_delivery",
            "verification_kind",
            "password_reset_token_hash",
            "password_reset_expires_at",
            "password_reset_sent_at",
        )
    }
    # Recheck expiry, identity, state and the exact token after any slow password work.
    key = {
        **token_filter(raw),
        "_id": doc["_id"],
        "email": doc["email"],
        "role": doc.get("role"),
        "verification_kind": doc.get("verification_kind"),
    }
    confirmed = await db.users.find_one_and_update(
        key,
        {"$set": values, "$unset": unset},
        projection={"name": 1, "email": 1, "role": 1},
        return_document=ReturnDocument.AFTER,
    )
    if not confirmed:
        raise HTTPException(400, BAD_LINK)
    return confirmed, setup
