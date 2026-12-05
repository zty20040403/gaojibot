"""Native sends use the common ordered pump; unknown outcomes are never replayed."""
import asyncio
import json
from threading import BoundedSemaphore

from ...delivery_types import SendReservation
from ...platform_delivery.sender import SenderPump, SenderSlots


class DiscordSender(SenderPump):
    def __init__(self, *args, rest, uploader=None, **kwargs):
        super().__init__(*args, slots=SenderSlots(8, BoundedSemaphore(8), BoundedSemaphore(16)), **kwargs)
        self.rest, self.uploader = rest, uploader

    async def _send(self, delivery_id):
        await self._fence()
        reservation = await self._calls(self.outbox.prepare, self.token, delivery_id)
        if not isinstance(reservation, SendReservation):
            return reservation
        await self._fence()
        denied = await self._calls(self.outbox.attempt_denial, self.token, reservation)
        if denied:
            return await self._calls(self.outbox.fail, self.token, delivery_id, denied, reservation=reservation)
        wire = json.loads(reservation.wire_json)
        try:
            uploads = ()
            if 'media' in wire:
                upload = await self._calls(self.uploader.read_uploaded, reservation.endpoint, wire['media'])
                uploads = (upload,)
                await self._fence()
                denied = await self._calls(self.outbox.attempt_denial, self.token, reservation)
                if denied:
                    return await self._calls(self.outbox.fail, self.token, delivery_id, denied, reservation=reservation)
            async with asyncio.timeout(max(0, reservation.send_by_at - self.outbox.clock())):
                message = await self.rest.create_message(reservation.endpoint.native_conversation_id.rsplit('/', 1)[-1],
                    wire['content'], nonce=wire['nonce'], allowed_mentions=wire['allowed_mentions'],
                    reply_to=wire['reply_to'], attachments=uploads)
        except asyncio.CancelledError:
            await asyncio.shield(self._calls(self.outbox.settle_send_error, self.token, delivery_id))
            raise
        return await self._record(reservation, message)
