create table Warehouse (name text unique);
create table Inspector (name text unique);
create table Tag (name text unique);
create table Shipment (
  number int unique,
  origin references Warehouse inverse departures,
  destination references Warehouse inverse arrivals,
  cost int check (cost >= 0),
  from origin to destination
);
create table Inspection (
  number int unique,
  inspector references Inspector inverse inspections,
  shipment references Shipment inverse inspections
);
create table Assignment (
  number int unique,
  shipment references Shipment inverse assignments on delete cascade,
  tag references Tag inverse assignments on delete restrict
)
