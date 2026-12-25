<Qucs Schematic 25.1.2>
<Properties>
  <View=0,0,1600,1000,1,0,0>
  <Grid=10,10,1>
</Properties>
<Symbol>
  <.ID 25 30 SUB>
  <Line -20 0 14 0 #000080 2 1>
  <Line -6 -14 0 28 #000080 2 1>
  <Line 0 -18 0 10 #000080 2 1>
  <Line 0 -5 0 10 #000080 2 1>
  <Line 0 8 0 10 #000080 2 1>
  <Line 0 -13 20 0 #000080 2 1>
  <Line 20 -13 0 -17 #000080 2 1>
  <Line 0 13 20 0 #000080 2 1>
  <Line 20 13 0 17 #000080 2 1>
  <Line 1 0 8 -4 #000080 2 1>
  <Line 9 -4 0 8 #000080 2 1>
  <Line 9 4 -8 -4 #000080 2 1>
  <Line 0 0 20 0 #000080 2 1>
  <Line 20 0 0 13 #000080 2 1>
  <.PortSym 20 -30 1 0>
  <.PortSym -20 0 2 0>
  <.PortSym 20 30 3 0>
</Symbol>
<Components>
  <SPICE X1 1 300 0 20 -26 0 0 "07_mosfet_switch_M1.cir" 1 "_netp1,_netp2,_netp3" 0 "yes" 0 "none" 0 "" 0>
  <Port P1 1 0 60 20 -26 0 0 "1" 1 "analog" 0>
  <Port P2 1 0 120 20 -26 0 0 "2" 1 "analog" 0>
  <Port P3 1 0 180 20 -26 0 0 "3" 1 "analog" 0>
</Components>
<Wires>
  <0 60 0 60 "p1" 10 30 0 "">
  <270 -30 270 -30 "p1" 280 -60 0 "">
  <0 120 0 120 "p2" 10 90 0 "">
  <330 -30 330 -30 "p2" 340 -60 0 "">
  <0 180 0 180 "p3" 10 150 0 "">
  <270 30 270 30 "p3" 280 0 0 "">
</Wires>
<Diagrams>
</Diagrams>
<Paintings>
</Paintings>
