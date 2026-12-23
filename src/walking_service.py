#!/usr/bin/env python3
"""
Flask backend service for calculating walking distances using NetworKit
NetworKit provides fast and efficient network analysis and shortest path calculations
"""

from flask import Flask, request, jsonify, send_from_directory
from flask_cors import CORS
import json
from pathlib import Path
import numpy as np
import time
import logging
import os
import sys
import pickle
from scipy.spatial import cKDTree
import functools

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

logger.info("Starting Spider Map Walking Service with NetworKit...")
logger.info(f"Python version: {sys.version}")
logger.info("Checking dependencies...")

try:
    import networkit as nk
    logger.info(f"NetworKit imported successfully, version: {nk.__version__}")
except ImportError as e:
    logger.error(f"Failed to import networkit: {e}")
    nk = None

try:
    import osmnx as ox
    logger.info(f"OSMnx imported successfully, version: {ox.__version__}")
except ImportError as e:
    logger.error(f"Failed to import osmnx: {e}")
    ox = None

app = Flask(__name__)
# Enable CORS for all routes and origins explicitly
CORS(app, resources={r"/*": {"origins": "*"}})

# Supported cities - complete configuration
CITIES = {
    'kathmandu': {
        'cache_prefix': 'ktm',
        'display_name': 'Kathmandu',
        'name': 'Kathmandu, Nepal',
        'center': [27.706, 85.315],
        'zoom': 13
    }
}

# Farthest a requested point may be from its nearest graph node before it
# counts as outside the walking network
MAX_SNAP_DISTANCE_M = 250

# Global variables to store the network
current_city = 'kathmandu'  # Track current city
networkit_graph = None
node_mapping = None  # Maps (lat, lng) to NetworKit node IDs
coordinate_mapping = None  # Maps NetworKit node IDs to (lat, lng)
_spatial_index = None
_spatial_node_ids = None

@app.route('/')
def home():
    """Serve the main map interface"""
    # Look for index.html in the parent directory of where this script is located
    root_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    return send_from_directory(root_dir, 'index.html')

@app.route('/api')
def api_info():
    """API information endpoint"""
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    cache_file = os.path.join(base_dir, 'CityData', 'ktm_walking_graph.pkl')
    cache_exists = os.path.exists(cache_file)
    cache_size_mb = os.path.getsize(cache_file) / (1024 * 1024) if cache_exists else 0
    
    return jsonify({
        "service": "Spider Map Walking Service with NetworKit",
        "status": "running",
        "city": "Kathmandu",
        "endpoints": {
            "/api": "API information",
            "/health": "Health check",
            "/walking-distances-batch": "POST - Calculate walking distances"
        },
        "networkit_loaded": networkit_graph is not None,
        "cache": {
            "exists": cache_exists,
            "size_mb": round(cache_size_mb, 1) if cache_exists else None
        }
    })

@app.route('/health')
def health_check():
    """Health check endpoint"""
    return jsonify({
        "status": "healthy",
        "networkit_available": nk is not None,
        "osmnx_available": ox is not None,
        "graph_loaded": networkit_graph is not None,
        "current_city": current_city
    })

@app.route('/api/cities')
def list_cities():
    """List all supported cities with complete information"""
    cities_list = []
    for key, config in CITIES.items():
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        cache_file = os.path.join(base_dir, 'CityData', f"{config['cache_prefix']}_walking_graph.pkl")
        stations_file = os.path.join(base_dir, 'CityData', f"{config['cache_prefix']}_stations.geojson")
        
        # Backward compatibility check for Mexico City
        if not os.path.exists(cache_file) and config['cache_prefix'] == 'cdmx':
            cache_file = 'cdmx_networkit_graph.pkl'
        
        # Count stations if file exists
        station_count = 0
        if os.path.exists(stations_file):
            try:
                with open(stations_file, 'r', encoding='utf-8') as f:
                    geojson_data = json.load(f)
                    station_count = len(geojson_data.get('features', []))
            except:
                station_count = 0
        
        cities_list.append({
            "key": key,
            "name": config['display_name'],
            "full_name": config.get('name', config['display_name']),
            "center": config.get('center', [0, 0]),
            "zoom": config.get('zoom', 10),
            "is_current": key == current_city,
            "data_available": {
                "walking_network": os.path.exists(cache_file),
                "stations": os.path.exists(stations_file),
                "station_count": station_count
            }
        })
    
    return jsonify({
        "cities": cities_list,
        "current_city": current_city,
        "current_city_info": {
            "key": current_city,
            "name": CITIES[current_city]['display_name'],
            "center": CITIES[current_city].get('center', [0, 0]),
            "zoom": CITIES[current_city].get('zoom', 10)
        }
    })

@app.route('/api/stations')
def get_stations():
    """Get stations for the current city"""
    try:
        cache_prefix = CITIES.get(current_city, {}).get('cache_prefix', 'ktm')
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        geojson_file = os.path.join(base_dir, 'CityData', f"{cache_prefix}_stations.geojson")
        
        if not os.path.exists(geojson_file):
            return jsonify({
                "stations": [],
                "city": current_city,
                "count": 0,
                "error": f"No stations file found for {current_city}"
            })
        
        logger.info(f"Loading stations from: {geojson_file}")
        with open(geojson_file, 'r', encoding='utf-8') as f:
            geojson_data = json.load(f)
        
        # Convert GeoJSON to simple station list
        stations = []
        for feature in geojson_data.get('features', []):
            if feature['geometry']['type'] == 'Point':
                coords = feature['geometry']['coordinates']
                lng, lat = coords[0], coords[1]  # GeoJSON uses [lng, lat] order
                
                station = {
                    'name': feature['properties'].get('name', 'Unknown Station'),
                    'lat': lat,
                    'lng': lng,
                    'osm_id': feature['properties'].get('osm_id', '')
                }
                stations.append(station)
        
        logger.info(f"Loaded {len(stations)} stations for {CITIES[current_city]['display_name']}")
        return jsonify({
            "stations": stations,
            "city": current_city,
            "city_name": CITIES[current_city]['display_name'],
            "count": len(stations)
        })
        
    except Exception as e:
        logger.error(f"Failed to load stations for {current_city}: {e}")
        return jsonify({
            "stations": [],
            "city": current_city,
            "count": 0,
            "error": str(e)
        })

@app.route('/api/cities/<city_key>', methods=['POST'])
def switch_city(city_key):
    """Switch to a different city"""
    global current_city, networkit_graph, node_mapping, coordinate_mapping, _spatial_index, _spatial_node_ids
    
    if city_key not in CITIES:
        return jsonify({
            "error": f"Unknown city: {city_key}",
            "available_cities": list(CITIES.keys())
        }), 400
    
    if city_key == current_city:
        return jsonify({
            "message": f"Already using {CITIES[city_key]['display_name']}",
            "city": city_key
        })
    
    logger.info(f"Switching from {CITIES[current_city]['display_name']} to {CITIES[city_key]['display_name']}")
    
    # Clear current data to force reload
    networkit_graph = None
    node_mapping = None
    coordinate_mapping = None
    _spatial_index = None
    _spatial_node_ids = None
    
    # Clear numpy arrays if they exist
    global _node_ids_array, _coords_array
    if '_node_ids_array' in globals():
        del _node_ids_array
    if '_coords_array' in globals():
        del _coords_array
        logger.info("Cleared node lookup arrays for new city")
    
    # Update current city
    current_city = city_key
    
    return jsonify({
        "message": f"Successfully switched to {CITIES[city_key]['display_name']}",
        "city": {
            "key": city_key,
            "name": CITIES[city_key]['display_name'],
            "full_name": CITIES[city_key].get('name', CITIES[city_key]['display_name']),
            "center": CITIES[city_key].get('center', [0, 0]),
            "zoom": CITIES[city_key].get('zoom', 10)
        }
    })

def load_networkit_graph():
    """Load the pre-built NetworKit graph for the current city"""
    global networkit_graph, node_mapping, coordinate_mapping
    
    if networkit_graph is not None:
        logger.info("NetworKit graph already loaded, returning cached version")
        return networkit_graph
    
    if nk is None:
        logger.error("NetworKit not available - cannot load graph")
        return None

    # Determine cache file based on current city
    cache_prefix = CITIES.get(current_city, {}).get('cache_prefix', 'ktm')
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    cache_file = os.path.join(base_dir, 'CityData', f"{cache_prefix}_walking_graph.pkl")
    
    logger.info(f"Checking for cached NetworKit graph: {cache_file}")
    
    if os.path.exists(cache_file):
        logger.info(f"Found cached graph file: {cache_file}")
        file_size = os.path.getsize(cache_file) / (1024 * 1024)  # Size in MB
        logger.info(f"Cache file size: {file_size:.1f} MB")
        
        load_start = time.time()
        try:
            with open(cache_file, 'rb') as f:
                data = pickle.load(f)
                networkit_graph = data['graph']
                node_mapping = data['node_mapping']
                coordinate_mapping = data['coordinate_mapping']
            
            # A file written by another NetworKit version can load without error but empty
            node_count = networkit_graph.numberOfNodes()
            if node_count != len(coordinate_mapping):
                logger.error(f"Loaded graph has {node_count} nodes but the file lists {len(coordinate_mapping)} node coordinates (NetworKit {nk.__version__})")
                logger.error("The installed NetworKit version may not match the file - check it against requirements.txt")
                networkit_graph = None  # do not keep the rejected graph cached
                return None

            load_time = time.time() - load_start
            logger.info(f"NetworKit graph loaded successfully from cache in {load_time:.2f}s")
            logger.info(f"Graph stats: {networkit_graph.numberOfNodes()} nodes, {networkit_graph.numberOfEdges()} edges")
            logger.info(f"Node mappings: {len(node_mapping)} coordinate mappings, {len(coordinate_mapping)} reverse mappings")
            return networkit_graph
            
        except Exception as e:
            logger.error(f"Failed to load cached NetworKit graph {cache_file}: {type(e).__name__}: {e}", exc_info=True)
            logger.error("Delete that file first - src/download_data.py skips the download while it exists")
    else:
        logger.error(f"No cached NetworKit graph found at {cache_file}")

    logger.error("Run src/download_data.py to build the walking graph, then start the service again")
    return None

def haversine_distance(lat1, lng1, lat2, lng2):
    """Calculate haversine distance between two points in meters"""
    R = 6371000  # Earth's radius in meters
    lat1_rad = np.radians(lat1)
    lat2_rad = np.radians(lat2)
    dlat = np.radians(lat2 - lat1)
    dlng = np.radians(lng2 - lng1)
    
    a = (np.sin(dlat/2)**2 + 
         np.cos(lat1_rad) * np.cos(lat2_rad) * np.sin(dlng/2)**2)
    c = 2 * np.arctan2(np.sqrt(a), np.sqrt(1-a))
    
    return R * c

def find_nearest_node(lat, lng):
    """Find the nearest NetworKit node to given coordinates - ULTRA-OPTIMIZED VERSION"""
    if not coordinate_mapping:
        return None
    
    # OPTIMIZED: Use pre-computed numpy arrays for vectorized operations
    global _node_ids_array, _coords_array, _spatial_index, _spatial_node_ids
    
    if '_node_ids_array' not in globals():
        # Build numpy arrays once and reuse (much faster)
        logger.info("Building optimized node lookup arrays...")
        _node_ids_array = np.array(list(coordinate_mapping.keys()))
        _coords_array = np.array(list(coordinate_mapping.values()))
        logger.info(f"Built arrays with {len(_node_ids_array)} nodes for ultra-fast lookup")
        
        # Build spatial index for nearest neighbor search
        _spatial_node_ids = _node_ids_array
        _spatial_index = cKDTree(_coords_array)
        logger.info("Built spatial index for fast nearest neighbor lookup")
    
    try:
        # Spatial index query for nearest neighbor
        distance, nearest_idx = _spatial_index.query([lat, lng], k=1)
        return _spatial_node_ids[nearest_idx]
        
    except Exception as e:
        logger.warning(f"Spatial lookup failed: {e}, falling back to simple method")
        # Fallback to simple method if spatial lookup fails
        min_distance = float('inf')
        nearest_node = None
        
        for node_id, (node_lat, node_lng) in coordinate_mapping.items():
            # Use simple Euclidean distance for speed
            distance = (lat - node_lat) ** 2 + (lng - node_lng) ** 2
            if distance < min_distance:
                min_distance = distance
                nearest_node = node_id
        
        return nearest_node

@app.route('/walking-distances-batch', methods=['POST', 'OPTIONS'])
def get_walking_distances_batch():
    """Calculate walking distances using NetworKit"""
    if request.method == 'OPTIONS':
        return '', 204
        
    try:
        global current_city, networkit_graph, node_mapping, coordinate_mapping, _spatial_index, _spatial_node_ids
        
        data = request.json
        logger.info(f"Received walking distances request for {len(data.get('stations', []))} stations")
        
        center_lat = data['center_lat']
        center_lng = data['center_lng']
        requested_city = data.get('city', current_city)  # Get requested city
        spider_legs = data.get('spider_legs', 5)  # Get number of spider legs, default to 5
        
        # Validate spider_legs parameter
        if not isinstance(spider_legs, int) or spider_legs < 1 or spider_legs > 8:
            spider_legs = 5
        
        logger.info(f"Calculating routes for {spider_legs} spider legs")
        
        # Route calculation for specific city if requested
        # Note: Since we only support Kathmandu now, we just ensure it matches
        if requested_city != current_city:
            logger.warning(f"Requested city {requested_city} does not match current city {current_city}")

        # CRITICAL: Always load stations from the current city's data file
        # Don't use stations from frontend - they might be from wrong city
        logger.info(f"Loading stations for current city: {CITIES[current_city]['display_name']}")
        cache_prefix = CITIES.get(current_city, {}).get('cache_prefix', 'ktm')
        base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        geojson_file = os.path.join(base_dir, 'CityData', f"{cache_prefix}_stations.geojson")
        
        if not os.path.exists(geojson_file):
            logger.error(f"No stations file found for {current_city}: {geojson_file}")
            return jsonify({
                'error': f'Station data not available for {CITIES[current_city]["display_name"]}',
                'city': current_city
            }), 404
        
        # Load stations from current city's data file
        with open(geojson_file, 'r', encoding='utf-8') as f:
            geojson_data = json.load(f)
        
        stations = []
        for feature in geojson_data.get('features', []):
            if feature['geometry']['type'] == 'Point':
                coords = feature['geometry']['coordinates']
                lng, lat = coords[0], coords[1]  # GeoJSON uses [lng, lat] order
                
                station = {
                    'name': feature['properties'].get('name', 'Unknown Station'),
                    'lat': lat,
                    'lng': lng,
                    'osm_id': feature['properties'].get('osm_id', '')
                }
                stations.append(station)
        
        logger.info(f"Using {len(stations)} stations from {CITIES[current_city]['display_name']} data file")
        
        # Check if graph is loaded, try to load if not
        graph = networkit_graph
        if graph is None:
            logger.warning(f"NetworKit graph not loaded for {current_city}, attempting to load now...")
            graph = load_networkit_graph()
            
        if graph is None:
            logger.error("NetworKit graph unavailable - cannot calculate distances")
            return jsonify({
                'error': 'NetworKit graph not available', 
                'details': 'Graph creation or loading failed',
                'suggestion': 'Check server logs for network creation errors'
            }), 500

        # Use NetworKit for ultra-fast calculations
        start_time = time.time()
        
        # Find nearest nodes (much faster lookup)
        node_lookup_start = time.time()
        center_node = find_nearest_node(center_lat, center_lng)
        if center_node is None:
            return jsonify({'error': 'Could not find nearest node to center point'}), 400
        
        # Reject points too far from the network instead of routing from a distant node.
        # The nearest node is picked in degree space (KD-tree on lat/lng), so this
        # can read up to ~13% above the true nearest; project to metres if 250 m must be exact.
        node_lat, node_lng = coordinate_mapping[center_node]
        snap_distance_m = float(haversine_distance(center_lat, center_lng, node_lat, node_lng))
        if snap_distance_m > MAX_SNAP_DISTANCE_M:
            logger.warning(f"Point ({center_lat}, {center_lng}) is {snap_distance_m:.0f} m from the nearest node - outside the walking network")
            return jsonify({
                'error': 'Point is outside the walking network',
                'code': 'outside_walking_network',
                'nearest_node_distance_m': round(snap_distance_m),
                'max_distance_m': MAX_SNAP_DISTANCE_M
            }), 400

        station_nodes = []
        valid_stations = []
        for station in stations:
            node = find_nearest_node(station['lat'], station['lng'])
            if node is not None:
                station_nodes.append(node)
                valid_stations.append(station)
        
        node_lookup_time = time.time() - node_lookup_start
        logger.info(f"NetworKit node lookup took: {node_lookup_time:.3f}s")
        
        # Calculate distances using NetworKit SSSP (Single Source Shortest Path)
        # Fast shortest path calculation using NetworKit
        distance_calc_start = time.time()
        
        # OPTIMIZED: Use single Dijkstra with path storage for both distances AND routes
        sssp = nk.distance.Dijkstra(graph, center_node, storePaths=True)
        sssp.run()
        
        # Get distances and prepare station data in one pass
        station_distances = []
        for i, (station, node) in enumerate(zip(valid_stations, station_nodes)):
            if graph.hasNode(node):
                dist = sssp.distance(node)
                if dist != float('inf'):
                    station_distances.append({
                        'station': station,
                        'station_node': node,
                        'distance': float(dist),
                        'index': i
                    })
        
        distance_calc_time = time.time() - distance_calc_start
        logger.info(f"NetworKit distance calculation (with paths): {distance_calc_time:.3f}s")
        
        # Sort by distance and take the closest stations needed
        route_calc_start = time.time()
        station_distances.sort(key=lambda x: x['distance'])
        closest_stations = station_distances[:10]
        logger.info(f"OPTIMIZED: Processing {len(closest_stations)} closest stations with single Dijkstra")
        
        # Extract routes from the SAME Dijkstra run (no additional algorithms needed!)
        results = []
        for station_data in closest_stations:
            station = station_data['station']
            station_node = station_data['station_node']
            
            try:
                # Extract path directly from the same Dijkstra result - MASSIVE speedup!
                path_nodes = sssp.getPath(station_node)
                
                # Convert node IDs to coordinates
                route_coords = []
                for node_id in path_nodes:
                    if node_id in coordinate_mapping:
                        lat, lng = coordinate_mapping[node_id]
                        route_coords.append([lat, lng])  # [lat, lng] format for Leaflet
                
                results.append({
                    'name': station['name'],
                    'lat': station['lat'],
                    'lng': station['lng'],
                    'distance': station_data['distance'],
                    'route': route_coords if len(route_coords) > 1 else []
                })
                    
            except Exception as route_error:
                logger.warning(f"Path extraction failed for {station['name']}: {route_error}")
                # Fallback without route
                results.append({
                    'name': station['name'],
                    'lat': station['lat'],
                    'lng': station['lng'],
                    'distance': station_data['distance'],
                    'route': []
                })
        
        route_calc_time = time.time() - route_calc_start
        total_time = time.time() - start_time
        
        logger.info(f"OPTIMIZED route calculation took: {route_calc_time:.3f}s (for {len(closest_stations)} stations)")
        logger.info(f"NetworKit total processing time: {total_time:.3f}s")
        logger.info(f"Performance improvement: Single Dijkstra eliminated {len(closest_stations)} separate BFS calls!")
        
        # Sort results by actual walking distance and return top N
        results.sort(key=lambda x: x['distance'])
        final_results = results[:spider_legs]
        logger.info(f"Final selection: Top {spider_legs} stations by actual walking distance from the {len(closest_stations)} candidates")
        
        return jsonify({'stations': final_results})
        
    except Exception as e:
        logger.error(f"NetworKit batch calculation error: {e}", exc_info=True)
        return jsonify({
            'error': str(e),
            'type': type(e).__name__,
            'networkit_loaded': networkit_graph is not None
        }), 500

if __name__ == '__main__':
    logger.info("Starting NetworKit-based walking service...")
    
    # Check if cached graph exists before starting
    defaults = CITIES.get(current_city, {})
    cache_prefix = defaults.get('cache_prefix', 'ktm')
    # CityData directory is expected to be in the parent directory of this script
    base_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
    cache_file = os.path.join(base_dir, 'CityData', f"{cache_prefix}_walking_graph.pkl")
    
    if os.path.exists(cache_file):
        file_size = os.path.getsize(cache_file) / (1024 * 1024)  # Size in MB
        logger.info(f"Found cached NetworKit graph: {cache_file} ({file_size:.1f} MB)")
        logger.info("Service will use cached graph for fast startup")
    
    # Pre-load the graph at startup for better performance
    logger.info("Pre-loading NetworKit graph...")
    graph_result = load_networkit_graph()
    
    if graph_result is not None:
        logger.info("NetworKit graph loaded successfully - service ready!")
    else:
        logger.error("Failed to load NetworKit graph - cannot start the service")
        sys.exit(1)
    
    # Get port from environment variable or default to 8081 (8080 is often taken on Windows)
    port = int(os.environ.get("PORT", 8081))
    
    logger.info(f"Starting Flask server on port {port}")
    app.run(host='0.0.0.0', port=port, debug=False)
