"""The onboarding earnings range (SVC-507):
``GET /providers/onboarding/earnings-range?service_id=&pincode=``.

Whole rupees as ints, not paise: the app's helper (``onboarding-earnings.ts``,
SVC-490) is typed in rupees. Never Decimal (a Decimal serialises as a JSON
string). No field has a default, so every one stays ``required`` in OpenAPI.
"""

from typing import Literal

from pydantic import BaseModel


class EarningsRangeResponse(BaseModel):
    # 25th / 75th percentile of the SPs' monthly earnings for the service in
    # the city, in whole rupees. Both 0 whenever ``confidence`` is "low".
    low: int
    high: int
    # "low": too little data (or an unknown city or service); the app shows its
    # generic placeholder instead of these figures.
    confidence: Literal["high", "low"]
