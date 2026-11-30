'''
Shipping method model
'''
from __future__ import annotations
from functools import reduce
import logging
from tempfile import _TemporaryFileWrapper
from typing import Any, Optional
from flask import current_app

from sqlalchemy import Boolean, Column, Integer, String, Text, select
from sqlalchemy.orm import relationship, reconstructor
from sqlalchemy.sql.schema import ForeignKey

from app import db
from app.models.address import Address
from app.models.country import Country
from app.models.base import BaseModel
from common.exceptions import NoShippingRateError

from .box import Box
from .consign_result import ConsignResult
from .shipping_contact import ShippingContact
from .shipping_item import ShippingItem
from .shipping_rate import ShippingRate

box_weights = {
    30000: 2200,
    20000: 1900,
    15000: 1400,
    10000: 1000,
    5000: 500,
    2000: 250
}

class Shipping(db.Model, BaseModel):  # type: ignore
    '''
    Shipping method model
    '''
    __tablename__ = 'shipping'

    name: str = Column(String(32)) # type: ignore
    type = ''
    enabled = Column(Boolean(), server_default="1")
    discriminator = Column(String(50))
    notification = Column(Text)
    subtype_code = Column(String(16), nullable=True)
    rates = relationship('ShippingRate', lazy='select', back_populates='shipping_method')
    params = relationship('ShippingParam', lazy='select')

    __mapper_args__ = {
        'polymorphic_on': discriminator, 
        'polymorphic_identity': 'default'
    }    
    
    _consign_implemented = False

    @reconstructor
    def init_on_load(self):
        self.__init__()

    def _are_all_products_shippable(self, products: list[str]) -> tuple[bool, list[str]]:
        '''Products are product keys or codes. A code may match products
        of several vendors, then all of them must be shippable'''
        from app.products.models.product import Product
        non_shippable_products = []
        for code in products:
            matching_products = Product.find_all_by_code(code)
            if not matching_products or not all(
                    len(p.available_shipping) == 0 or self in p.available_shipping
                    for p in matching_products):
                non_shippable_products.append(code)
        if non_shippable_products:
            logging.debug("These products are not shippable by %s: %s",
                          self, non_shippable_products)
        return len(non_shippable_products) == 0, non_shippable_products

    def can_ship(self, country: Country, weight: int, products: list[str]=[]) -> tuple[bool, str]:
        all_shippable, bad_products = self._are_all_products_shippable(products)
        if not all_shippable:
            logging.debug("Not all products are shippable to %s by %s", country, self)
            return False, f"Products not shippable by this method: {', '.join(bad_products)}"
        if not country:
            return True, ""
        try:
            self.get_shipping_cost(country, weight)
            return True, ""
        except NoShippingRateError:
            logging.debug("Couldn't get shipping cost to %s by %s", country, self)
            return False, f"No shipping rate to {country.name}"
        
    def is_ready_to_ship(self, order) -> tuple[bool, str]:
        '''Checks whether *order* can be handed over for shipping, i.e. moved
        to ready_to_ship or shipped.  Unlike can_ship(), which tells whether
        the method may be chosen for an order, this checks that the order has
        everything the method needs to actually ship it.

        :param Order order: order to check
        :returns tuple[bool, str]: readiness flag and, if not ready, the reason'''
        return True, ""

    def consign(self, sender: Address, sender_contact: ShippingContact,
                recipient: Address, rcpt_contact: ShippingContact,
                items: list[ShippingItem], boxes: list[Box], config: dict[str, Any]
                ) -> ConsignResult:
        '''Creates consignment at shipping provider.

        :param Address sender: sender's address
        :param ShippingContact sender_contact: contact information of the sender
        :param Address recipient: recipient's address
        :param ShippingContact rcpt_contact: contact information of the recipient
        :param list[ShippingItem] items: items to be shipped
        :param list[Box] boxes: boxes to be shipped
        :param dict[str, Any] config: configuration to be used for shipping provider
        :returns str: consignment ID
        :raises NotImplementedError: In case the consignment functionality
            is not implemented by a shipping provider'''
        raise NotImplementedError()
    
    def get_shipping_items(self, items: list[str]) -> list[ShippingItem]:
        '''Build shipping items list out of explicitly provided manifest
        :param list[str] items: list of items in "/" separated strings
        :returns list[ShippingItem]: list of ShippingItem objects'''
        raise NotImplementedError()
    
    def get_edit_url(self) -> str:
        '''Returns URL for editing the shipping method'''
        return ''
    
    def _get_print_label_url(self) -> str:
        '''Returns URL of printing label for the shipping method.
        URL should accept `order_id` parameter'''
        return ''

    def get_customs_label(self, order) -> tuple[_TemporaryFileWrapper, str]:
        '''Generates a customs label. Returns a temporary file object
        
        :param Order order: Order object to generate customs label for
        :returns tuple[_TemporaryFileWrapper, str]: tuple of temporary label file 
            object and file extension
        :raises NotImplementedError: In case the shipping method doesn't have
            customs label generation implemented'''
        raise NotImplementedError(f"{self.__class__} has no this method implemented")

    def get_shipping_cost(self, destination: str, weight: int) -> int:
        '''
        Returns shipping cost in base currency to provided destination for provided weight

        :param destination: destination (mostly country)
        :param weight: shipment weight in grams
        '''
        weight = int(weight) if weight is not None else 0
        if isinstance(destination, Country):
            destination = destination.id #type: ignore
        rate = db.session.execute(
            select(ShippingRate).where(
                ShippingRate.shipping_method_id == self.id,
                ShippingRate.destination == destination,
                ShippingRate.weight >= weight
            ).order_by(ShippingRate.weight)
        ).scalars().first()
        if rate:
            return rate.rate
        raise NoShippingRateError()
    
    def is_consignable(self):
        if not (current_app.config.get("SHIPPING_AUTOMATION") and
                current_app.config['SHIPPING_AUTOMATION']['enabled']):
            return False
        return self._consign_implemented
    
    def to_dict(self):
        return {
            'id': self.id,
            'name': self.name,
            'type': self.discriminator,
            'enabled': self.enabled,
            'is_consignable': self.is_consignable(),
            'notification': self.notification,
            'params': [param.to_dict() for param in self.params],
            'edit_url': self.get_edit_url(),
            'links': {
                'edit': self.get_edit_url(),
                'print_label': self._get_print_label_url()
            }
        }

    @staticmethod
    def get_box_weight(package_weight):
        return reduce(
            lambda acc, box: box[1] if package_weight < box[0] else acc,
            box_weights.items(), 0
        ) if package_weight > 0 \
        else 0

class NoShipping(Shipping):
    __mapper_args__ = {'polymorphic_identity': 'noshipping'} #type: ignore
    @property
    def name(self):
        return super().name or 'No shipping'

    def can_ship(self, country: Country, weight: int, products: list[str]=[]) -> tuple[bool, str]:
        all_shippable, bad_products = self._are_all_products_shippable(products)
        if not all_shippable:
            return False, f"Products not shippable by this method: {', '.join(bad_products)}"
        return True, ""

    def get_shipping_cost(self, destination, weight):
        return 0

class PostponeShipping(NoShipping):
    __mapper_args__ = {'polymorphic_identity': 'postpone'} #type: ignore

    @property
    def name(self):
        return "Postpone shipping"

class ShippingParam(db.Model, BaseModel): #type: ignore
    '''Additional Shipping parameter'''
    __tablename__ = 'shipping_params'

    shipping_id = Column(Integer, ForeignKey('shipping.id'))
    label = Column(String(128))
    name = Column(String(128))
    type = Column(String(32))

    def to_dict(self):
        return {
            'label': self.label,
            'name': self.name,
            'type': self.type
        }
